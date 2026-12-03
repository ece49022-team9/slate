import argparse
import asyncio
import json
import math
import os
import random
import subprocess
import wave
from contextlib import contextmanager
from pathlib import Path

from slate.breadboard import breadboard, build_image, tone
from slate.display import mic_slot_pcm
from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed

TOKEN = "slate-offline-fixture"
RATE = 16000
REPLY = tone(500, 6000, 0.6, RATE)
CLIPS = Path(__file__).resolve().parents[1] / ".local/sprint3/turns/clips"


@contextmanager
def provision(url: str):
    keys = {"SLATE_CLOUD_URL": url, "SLATE_DEVICE_TOKEN": TOKEN}
    previous = {key: os.environ.get(key) for key in keys}
    os.environ.update(keys)
    try:
        yield
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def speech(clips: Path, name: str, gain: float) -> list[int]:
    path = clips / name
    if not path.exists():
        return tone(220, 9000, 1.4, RATE)
    raw = subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-i",
            str(path),
            "-f",
            "s16le",
            "-ac",
            "1",
            "-ar",
            str(RATE),
            "-",
        ],
        check=True,
        capture_output=True,
    ).stdout
    samples = [
        int.from_bytes(raw[i : i + 2], "little", signed=True)
        for i in range(0, len(raw), 2)
    ]
    return [max(-32768, min(32767, round(s * gain))) for s in samples]


class Cloud:
    def __init__(self) -> None:
        self.sockets: asyncio.Queue = asyncio.Queue()
        self.frames: asyncio.Queue = asyncio.Queue()
        self.audio_frames = 0
        self.states: list[dict] = []
        self.socket = None

    async def handler(self, socket) -> None:
        assert socket.request.headers["Authorization"] == f"Bearer {TOKEN}"
        self.socket = socket
        await self.sockets.put(socket)
        try:
            async for frame in socket:
                if isinstance(frame, bytes):
                    self.audio_frames += 1
                    continue
                document = json.loads(frame)
                if document.get("type") == "device_state":
                    self.states.append(document)
                await self.frames.put(document)
        except ConnectionClosed:
            return

    async def expect(self, kind: str, seconds: float = 20) -> dict:
        async with asyncio.timeout(seconds):
            while True:
                document = await self.frames.get()
                if document["type"] == kind:
                    return document

    async def answer(
        self,
        turn: str,
        text: str,
        expects_reply: bool = False,
        answer_for: str | None = None,
        before_final=None,
    ) -> None:
        await self.socket.send(
            json.dumps(
                {"type": "transcript", "turn_id": turn, "text": "ok", "final": True}
            )
        )
        await self.socket.send(
            json.dumps({"type": "reply", "turn_id": turn, "text": text, "final": False})
        )
        pcm = b"".join(int(s).to_bytes(2, "little", signed=True) for s in REPLY)
        for offset in range(0, len(pcm), 640):
            await self.socket.send(pcm[offset : offset + 640])
        if before_final is not None:
            await before_final()
        final = {"type": "reply", "turn_id": turn, "text": text, "final": True}
        if expects_reply:
            final["expects_reply"] = True
        if answer_for is not None:
            final["answer_for"] = answer_for
        await self.socket.send(json.dumps(final))


async def turn_line(bench, text: str, seconds: float = 20) -> float:
    await bench.link.wait_for(text, seconds)
    return bench.now / 1e9


def rms_db(samples: list[int]) -> float:
    energy = sum(s * s for s in samples) / max(1, len(samples))
    return 10 * math.log10(max(energy, 1e-9) / 32768**2)


def bed(noise: Path, seconds: float, level_db: float) -> list[int]:
    if noise.exists():
        with wave.open(str(noise)) as source:
            raw = source.readframes(source.getnframes())
        base = [
            int.from_bytes(raw[i : i + 2], "little", signed=True)
            for i in range(0, len(raw), 2)
        ]
    else:
        rng = random.Random(3)
        base = [rng.randint(-300, 300) for _ in range(RATE)]
    gain = 10 ** ((level_db - rms_db(base)) / 20)
    count = int(seconds * RATE)
    return [round(base[i % len(base)] * gain) for i in range(count)]


def mix(noise: list[int], voice: list[int], at: float, level_db: float) -> list[int]:
    gain = 10 ** ((level_db - rms_db(voice)) / 20)
    out = list(noise)
    start = int(at * RATE)
    for i, sample in enumerate(voice):
        if start + i < len(out):
            out[start + i] = max(
                -32768, min(32767, out[start + i] + round(sample * gain))
            )
    return out


async def loud_room(bench, cloud: Cloud, clips: Path) -> dict:
    room_db, voice_db = -44.0, -34.0
    request = speech(clips, "wake_request-daniel.mp3", 1.0)
    follow = speech(clips, "follow_up-daniel.mp3", 1.0)
    first_half = speech(clips, "first_half-daniel.mp3", 1.0)
    second_half = speech(clips, "second_half-daniel.mp3", 1.0)
    result: dict = {"loud_room_db": room_db, "loud_room_voice_db": voice_db}
    await bench.sleep(6.0)
    noise = clips.parents[1] / "board-capture/board_noise.wav"
    track = bed(noise, 1.0 + len(request) / RATE + 14.0, room_db)
    track = mix(track, request, 0.5, voice_db)
    gap = 0.5 + len(request) / RATE + 6.0
    track = mix(track, follow, gap, voice_db)
    bench.link.type("h")
    start = await cloud.expect("start")
    turn = start["turn_id"]
    await cloud.socket.send(json.dumps({"type": "turn", "turn_id": turn}))
    began = bench.now / 1e9
    bench.feed(mic_slot_pcm(track, bench.slot))
    await bench.sleep(0.5 + len(request) / RATE)
    bench.link.type("j")
    await cloud.expect("end")
    await cloud.answer(turn, "It is noon.")
    await turn_line(bench, "-> FOLLOW_UP", 30)
    result["loud_room_follow_up_opened"] = True
    start = await cloud.expect("start", 60)
    result["loud_room_follow_up_started_s_after_speech"] = round(
        bench.now / 1e9 - (began + gap), 3
    )
    assert start.get("origin") == "follow_up", start
    turn = start["turn_id"]
    await cloud.socket.send(json.dumps({"type": "turn", "turn_id": turn}))
    await cloud.expect("end", 30)
    result["loud_room_speech_end_to_end_frame_s"] = round(
        bench.now / 1e9 - (began + gap + len(follow) / RATE), 3
    )
    await cloud.socket.send(json.dumps({"type": "cancelled", "turn_id": turn}))
    remaining = began + len(track) / RATE - bench.now / 1e9
    await bench.sleep(max(1.0, remaining + 0.5))
    pause = bed(
        noise, 0.3 + (len(first_half) + len(second_half)) / RATE + 1.2 + 1.0, room_db
    )
    pause = mix(pause, first_half, 0.3, voice_db)
    resume = 0.3 + len(first_half) / RATE + 1.2
    pause = mix(pause, second_half, resume, voice_db)
    mark = len(bench.link.lines)
    bench.link.type("h")
    start = await cloud.expect("start")
    turn = start["turn_id"]
    await cloud.socket.send(json.dumps({"type": "turn", "turn_id": turn}))
    bench.feed(mic_slot_pcm(pause, bench.slot))
    await bench.sleep(resume + len(second_half) / RATE)
    split = "LISTENING -> THINKING" in "\n".join(bench.link.lines[mark:])
    assert not split, "the held turn ended during its pause"
    bench.link.type("j")
    await cloud.expect("end")
    result["loud_room_held_turn_survives_a_1_2_s_pause"] = True
    return result


LINES: list[list[str]] = []


async def held_turn(bench, cloud: Cloud, voice: list[int]) -> str:
    bench.link.type("h")
    start = await cloud.expect("start")
    turn = start["turn_id"]
    await cloud.socket.send(json.dumps({"type": "turn", "turn_id": turn}))
    bench.feed(mic_slot_pcm(voice, bench.slot))
    await bench.sleep(len(voice) / RATE + 0.3)
    bench.link.type("j")
    await cloud.expect("end")
    return turn


async def ask(cloud: Cloud, turn: str, request: str, voice: bool) -> None:
    approval = {
        "type": "approval",
        "turn_id": turn,
        "run_id": "run-1",
        "request_id": request,
        "command": "Send Mom: Running late",
        "voice": voice,
    }
    await cloud.answer(
        turn,
        "Slate wants to send a text to Mom. Yes or no?",
        answer_for=request,
        before_final=lambda: cloud.socket.send(json.dumps(approval)),
    )


async def voice_approval(bench, cloud: Cloud, clips: Path) -> dict:
    request = speech(clips, "wake_request-river.mp3", 1.0)
    answer = speech(clips, "question_answer-river.mp3", 1.0)
    result: dict = {}
    await bench.sleep(8.0)
    turn = await held_turn(bench, cloud, request)
    await ask(cloud, turn, "req-voice", True)
    await turn_line(bench, "SPEAKING -> APPROVAL", 30)
    asked = bench.now / 1e9
    await bench.sleep(0.6)
    mark = len(bench.link.lines)
    bench.feed(mic_slot_pcm(answer, bench.slot))
    fed = bench.now / 1e9
    start = await cloud.expect("start", 60)
    assert start.get("origin") == "approval", start
    result["voice_answer_started_s_after_speech"] = round(bench.now / 1e9 - fed, 3)
    await bench.link.wait_for("listening for a spoken answer to req-voice", 10)
    lines = "\n".join(bench.link.lines[mark:])
    assert "superseded by a new turn" not in lines, (
        "the answer turn closed the approval"
    )
    answer_turn = start["turn_id"]
    await cloud.socket.send(json.dumps({"type": "turn", "turn_id": answer_turn}))
    await cloud.expect("end", 30)
    await cloud.socket.send(
        json.dumps({"type": "approval_cleared", "request_id": "req-voice"})
    )
    await cloud.answer(answer_turn, "Sent.")
    await turn_line(bench, "-> FOLLOW_UP", 30)
    result["voice_answer_window_opened_after_question_s"] = round(fed - asked, 3)
    await turn_line(bench, "FOLLOW_UP -> IDLE", 15)
    await bench.sleep(1.0)
    turn = await held_turn(bench, cloud, request)
    await ask(cloud, turn, "req-button", False)
    await turn_line(bench, "SPEAKING -> APPROVAL", 30)
    before = cloud.audio_frames
    await bench.sleep(0.6)
    bench.feed(mic_slot_pcm(answer, bench.slot))
    await bench.sleep(len(answer) / RATE + 1.5)
    assert cloud.audio_frames == before, (
        "speech opened the mic without a voice approval"
    )
    result["no_window_without_voice_approval"] = True
    bench.link.type("p")
    approve = await cloud.expect("approve", 15)
    assert approve["choice"] == "deny", approve
    result["button_still_answers"] = True
    return result


async def run(realtime: bool, clips: Path) -> dict:
    cloud = Cloud()
    report: dict = {}
    request = speech(clips, "wake_request-bella.mp3", 1.0)
    follow = speech(clips, "follow_up-bella.mp3", 1.0)
    async with serve(cloud.handler, "127.0.0.1", 0, compression=None) as server:
        port = server.sockets[0].getsockname()[1]
        with provision(f"http://10.0.2.2:{port}"):
            async with breadboard(realtime=realtime) as bench:
                LINES.append(bench.link.lines)
                async with asyncio.timeout(30):
                    await cloud.sockets.get()
                await cloud.expect("hello")
                await bench.link.wait_for("slate.cloud: connected", 20)
                state = await cloud.expect("device_state")
                assert state["resting"] is True, state

                bench.link.type("p")
                await bench.link.wait_for("slate.button: serial PRESS", 10)
                await bench.sleep(0.3)
                assert cloud.audio_frames == 0, "a quick press from idle opened the mic"
                report["quick_press_in_idle_sends_nothing"] = True

                bench.link.type("h")
                start = await cloud.expect("start")
                assert start.get("origin") == "button", start
                turn = start["turn_id"]
                await cloud.socket.send(json.dumps({"type": "turn", "turn_id": turn}))
                bench.feed(mic_slot_pcm(request, bench.slot))
                await bench.sleep(len(request) / RATE + 0.5)
                held_frames = cloud.audio_frames
                assert held_frames > 0, "no audio while held"
                released = bench.now / 1e9
                bench.link.type("j")
                await cloud.expect("end")
                report["release_to_end_frame_s"] = round(bench.now / 1e9 - released, 3)

                await cloud.answer(turn, "It is noon.", expects_reply=True)
                opened = await turn_line(bench, "-> FOLLOW_UP", 30)
                report["follow_up_opened"] = True
                before = cloud.audio_frames
                await bench.sleep(1.0)
                assert cloud.audio_frames == before, (
                    "the quiet follow-up window sent audio"
                )
                report["quiet_window_sends_nothing"] = True

                bench.feed(mic_slot_pcm(follow, bench.slot))
                fed = bench.now / 1e9
                start = await cloud.expect("start")
                assert start.get("origin") == "follow_up", start
                report["follow_up_start_after_speech_s"] = round(
                    bench.now / 1e9 - fed, 3
                )
                turn = start["turn_id"]
                await cloud.socket.send(json.dumps({"type": "turn", "turn_id": turn}))
                speech_end = fed + len(follow) / RATE
                await cloud.expect("end", 30)
                report["speech_end_to_end_frame_no_hint_s"] = round(
                    bench.now / 1e9 - speech_end, 3
                )
                report["window_opened_at_s"] = round(opened, 3)

                await cloud.answer(turn, "Tomorrow is sunny.")
                await turn_line(bench, "-> FOLLOW_UP", 30)
                window = bench.now / 1e9
                await turn_line(bench, "FOLLOW_UP -> IDLE", 15)
                report["follow_up_window_s"] = round(bench.now / 1e9 - window, 3)

                bench.link.type("h")
                start = await cloud.expect("start")
                turn = start["turn_id"]
                await cloud.socket.send(json.dumps({"type": "turn", "turn_id": turn}))
                bench.link.type("j")
                cancelled = await cloud.expect("cancel")
                report["hold_without_speech_cancels"] = cancelled["turn_id"] == turn

                bench.link.type("h")
                start = await cloud.expect("start")
                turn = start["turn_id"]
                await cloud.socket.send(json.dumps({"type": "turn", "turn_id": turn}))
                bench.feed(mic_slot_pcm(request, bench.slot))
                await bench.sleep(len(request) / RATE * 0.6)
                await cloud.socket.send(
                    json.dumps(
                        {"type": "endpoint", "turn_id": turn, "state": "pending"}
                    )
                )
                await bench.sleep(len(request) / RATE * 0.4 + 0.05)
                await cloud.socket.send(
                    json.dumps({"type": "endpoint", "turn_id": turn, "state": "done"})
                )
                hinted = bench.now / 1e9
                bench.link.type("j")
                await cloud.expect("end")
                report["held_release_with_done_hint_s"] = round(
                    bench.now / 1e9 - hinted, 3
                )

                await cloud.answer(turn, "Here is a long answer.")
                await turn_line(bench, "-> SPEAKING", 30)
                pressed = bench.now / 1e9
                bench.link.type("p")
                await cloud.expect("cancel")
                await bench.link.wait_for("slate.speaker: stopped by the button", 10)
                report["press_stops_speech_s"] = round(bench.now / 1e9 - pressed, 3)

                bench.link.type("d")
                await turn_line(bench, "-> MUTED", 10)
                muted_state = await cloud.expect("device_state")
                while not muted_state["muted"]:
                    muted_state = await cloud.expect("device_state")
                before = cloud.audio_frames
                bench.feed(mic_slot_pcm(request, bench.slot))
                await bench.sleep(len(request) / RATE + 0.5)
                assert cloud.audio_frames == before, "audio left the board while muted"
                await cloud.socket.send(json.dumps({"type": "settings", "mute": False}))
                await bench.sleep(0.3)
                assert "MUTED -> IDLE" not in "\n".join(bench.link.lines[-20:]), (
                    "remote unmute"
                )
                report["muted_sends_nothing_and_remote_cannot_unmute"] = True
                bench.link.type("d")
                await turn_line(bench, "MUTED -> IDLE", 10)
                report["double_press_unmutes"] = True
                report.update(await loud_room(bench, cloud, clips))
                report.update(await voice_approval(bench, cloud, clips))
    return report


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--realtime", action="store_true")
    parser.add_argument("--no-build", action="store_true")
    parser.add_argument("--clips", type=Path, default=CLIPS)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    if not args.no_build:
        build_image("sim")
    try:
        report = asyncio.run(run(args.realtime, args.clips))
    finally:
        lines = LINES[-1] if LINES else []
        trace = [line for line in lines if line.startswith(("slate.turn", "slate.mic"))]
        print("\n".join(trace[-60:]))
    text = json.dumps(report, indent=1)
    print(text)
    print("slate.turns.check: ok")
    if args.out:
        args.out.write_text(text + "\n")


if __name__ == "__main__":
    main()
