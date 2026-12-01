import argparse
import json
import re
import statistics
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from wake_board_test import Board  # noqa: E402

TURN = re.compile(r"slate\.turn: (\w+) -> (\w+) origin=(\w+)")
ECHO = re.compile(r"slate\.echo: t=(\d+) level_db=(-?[0-9.]+) playing=(\d)")
TONE = re.compile(r"slate\.echo: tone (\d+) starts at (\d+) ms")
PASS = {
    "turns_started_every_time": True,
    "speech_end_to_thinking_median_s": 0.9,
    "speech_end_to_thinking_max_s": 1.6,
    "follow_up_window_closes_between_s": [5.0, 9.5],
    "button_stop_s": 0.3,
    "muted_wake_opens_nothing": True,
}


@dataclass
class Turn:
    name: str
    voice: str
    started: bool = False
    origin: str = ""
    speech_end_to_listening_s: float | None = None
    speech_end_to_thinking_s: float | None = None
    thinking_to_reply_audio_s: float | None = None
    speech_end_to_reply_audio_s: float | None = None
    follow_up_opened: bool = False
    notes: list[str] = field(default_factory=list)


def transitions(lines: list[tuple[float, str]]) -> list[tuple[float, str, str, str]]:
    found = []
    for when, line in lines:
        match = TURN.search(line)
        if match:
            found.append((when, *match.groups()))
    return found


def latest(lines, after: str) -> float | None:
    found = [when for when, _, new, _ in transitions(lines) if new == after]
    return found[-1] if found else None


def first(
    lines, start: float, before: str | None, after: str, origin: str | None = None
):
    for when, old, new, how in transitions(lines):
        if when < start:
            continue
        if new == after and (before is None or old == before):
            if origin is None or how == origin:
                return when, how
    return None


def echo_report(lines: list[tuple[float, str]]) -> dict:
    levels = []
    tones = []
    for _, line in lines:
        match = ECHO.search(line)
        if match:
            levels.append((int(match[1]), float(match[2])))
        match = TONE.search(line)
        if match:
            tones.append((int(match[1]), int(match[2])))
    if not levels or not tones:
        return {"measured": False}
    room = [level for t, level in levels if t < tones[0][1]]
    floor = statistics.median(room) if room else None
    report = {"measured": True, "room_median_db": floor, "tones": []}
    for index, (amplitude, start) in enumerate(tones):
        end = tones[index + 1][1] if index + 1 < len(tones) else start + 1500
        during = [(t, level) for t, level in levels if start <= t < end]
        peak = max((level for _, level in during), default=None)
        rise = next(
            (
                t - start
                for t, level in during
                if floor is not None and level >= floor + 6
            ),
            None,
        )
        tail = next(
            (
                t - (start + 500)
                for t, level in during
                if t >= start + 500 and floor is not None and level < floor + 3
            ),
            None,
        )
        report["tones"].append(
            {
                "amplitude": amplitude,
                "peak_db": peak,
                "above_room_db": None
                if peak is None or floor is None
                else peak - floor,
                "rise_ms": rise,
                "decay_after_tone_ms": tail,
            }
        )
    return report


def play(clip: Path) -> float:
    started = time.monotonic()
    subprocess.run(["afplay", str(clip)], check=True)
    return started


def held_play(board: Board, clip: Path, speech_end_s: float) -> tuple[float, float]:
    player = subprocess.Popen(["afplay", str(clip)])
    started = time.monotonic()
    time.sleep(max(0.0, started + speech_end_s + 0.15 - time.monotonic()))
    board.send("j")
    released = time.monotonic()
    player.wait()
    return started + speech_end_s, released


class Run:
    def __init__(self, board: Board, clips: Path) -> None:
        self.board = board
        self.clips = clips
        manifest = json.loads((clips / "manifest.json").read_text())
        self.meta = {c["file"]: c for c in manifest["clips"] if c["ok"]}

    def clip(self, kind: str, voice: str) -> tuple[Path, dict]:
        name = f"{kind}-{voice.lower()}.mp3"
        if name not in self.meta:
            raise SystemExit(
                f"slate.turn.test: no usable clip {name}; run turn_clips.py"
            )
        return self.clips / name, self.meta[name]

    def say(self, kind: str, voice: str) -> float:
        path, meta = self.clip(kind, voice)
        started = play(path)
        return started + meta["speech_end_s"]

    def state(self) -> str:
        states = [line for _, line in self.board.since(0) if "slate.state: " in line]
        return states[-1].rsplit(" ", 1)[-1] if states else ""

    def wait_turn(
        self, start: float, after: str, seconds: float, before=None, origin=None
    ):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            hit = first(self.board.since(start), start, before, after, origin)
            if hit:
                return hit
            time.sleep(0.05)
        return None

    def measure(self, turn: Turn, start: float, speech_end: float) -> None:
        listening = self.wait_turn(start, "LISTENING", 3.0)
        if listening is None:
            turn.notes.append("never started listening")
            return
        turn.started = True
        turn.origin = listening[1]
        turn.speech_end_to_listening_s = listening[0] - speech_end
        thinking = self.wait_turn(start, "THINKING", 12.0, before="LISTENING")
        if thinking is None:
            turn.notes.append("never left listening")
            return
        turn.speech_end_to_thinking_s = thinking[0] - speech_end
        audio = self.board.wait_for("slate.speaker: reply audio", thinking[0], 30.0)
        if audio is None:
            turn.notes.append("no reply audio")
            return
        heard = next(
            t
            for t, line in self.board.since(thinking[0])
            if "slate.speaker: reply audio" in line
        )
        turn.thinking_to_reply_audio_s = heard - thinking[0]
        turn.speech_end_to_reply_audio_s = heard - speech_end
        turn.follow_up_opened = (
            self.wait_turn(thinking[0], "FOLLOW_UP", 60.0) is not None
        )

    def conversation(self, voice: str) -> list[Turn]:
        turns = []
        first_turn = Turn("wake request", voice)
        start = time.monotonic()
        end = self.say("wake_request", voice)
        self.measure(first_turn, start, end)
        turns.append(first_turn)
        if not first_turn.started:
            held = Turn("held request after a missed wake word", voice)
            start = time.monotonic()
            self.board.send("h")
            time.sleep(0.4)
            path, meta = self.clip("wake_request", voice)
            end, released = held_play(self.board, path, meta["speech_end_s"])
            self.measure(held, start, released)
            held.notes.append(f"released {released - end:.2f} s after speech ended")
            turns.append(held)
        follow = Turn("follow-up without the wake word", voice)
        start = time.monotonic()
        time.sleep(0.5)
        end = self.say("follow_up", voice)
        self.measure(follow, start, end)
        turns.append(follow)
        again = Turn("second Hey Slate right after an answer", voice)
        start = time.monotonic()
        end = self.say("wake_again", voice)
        self.measure(again, start, end)
        turns.append(again)
        return turns

    def window_close(self) -> float | None:
        opened = latest(self.board.since(time.monotonic() - 60), "FOLLOW_UP")
        if opened is None:
            return None
        closed = self.wait_turn(opened, "IDLE", 12.0, before="FOLLOW_UP")
        return None if closed is None else closed[0] - opened

    def mid_sentence(self, voice: str) -> dict:
        settle = time.monotonic() + 15
        while time.monotonic() < settle and self.state() != "0":
            time.sleep(0.2)
        self.board.send("h")
        hold = time.monotonic()
        first_half, _ = self.clip("first_half", voice)
        second_half, meta = self.clip("second_half", voice)
        play(first_half)
        time.sleep(1.2)
        began = time.monotonic()
        _, released = held_play(self.board, second_half, meta["speech_end_s"])
        early = first(self.board.since(hold), hold, "LISTENING", "THINKING")
        early = early if early is not None and early[0] < released else None
        thinking = self.wait_turn(hold, "THINKING", 3.0, before="LISTENING")
        return {
            "held_turn_split_by_the_pause": early is not None and early[0] < began,
            "release_to_thinking_s": None
            if thinking is None
            else thinking[0] - released,
            "speech_end_s": meta["speech_end_s"],
        }

    def button_stop(self, voice: str) -> dict:
        start = time.monotonic()
        self.say("wake_request", voice)
        audio = self.board.wait_for("slate.speaker: reply audio", start, 30.0)
        if audio is None:
            return {"measured": False}
        time.sleep(0.3)
        pressed = time.monotonic()
        self.board.send("p")
        stopped = self.board.wait_for(
            "slate.speaker: stopped by the button", pressed, 2.0
        )
        idle = self.wait_turn(pressed, "IDLE", 2.0, before="SPEAKING")
        stop_s = None
        if stopped is not None:
            stop_s = next(
                t - pressed
                for t, line in self.board.since(pressed)
                if "stopped by the button" in line
            )
        return {
            "measured": True,
            "stop_s": stop_s,
            "back_to_idle": idle is not None,
        }

    def muted_wake(self, voice: str) -> dict:
        self.board.send("d")
        time.sleep(0.5)
        start = time.monotonic()
        self.say("wake_again", voice)
        time.sleep(2.0)
        opened = first(self.board.since(start), start, None, "LISTENING")
        self.board.send("d")
        time.sleep(0.5)
        return {"wake_opened_mic_while_muted": opened is not None}


def verdict(report: dict) -> dict:
    turns = [Turn(**t) for t in report["turns"]]
    ends = [
        t.speech_end_to_thinking_s
        for t in turns
        if t.speech_end_to_thinking_s is not None and not t.name.startswith("held")
    ]
    releases = [
        t.speech_end_to_thinking_s
        for t in turns
        if t.speech_end_to_thinking_s is not None and t.name.startswith("held")
    ]
    closes = [c for c in report["window_close_s"] if c is not None]
    low, high = PASS["follow_up_window_closes_between_s"]
    checks = {
        "every turn started": all(
            t.started for t in turns if not t.name.startswith("wake request")
        ),
        "follow-up needed no wake word": all(
            t.origin == "follow_up" for t in turns if t.name.startswith("follow-up")
        ),
        "end of turn fast": bool(ends)
        and statistics.median(ends) <= PASS["speech_end_to_thinking_median_s"]
        and max(ends) <= PASS["speech_end_to_thinking_max_s"],
        "held turn ends on release": all(r <= 0.5 for r in releases),
        "follow-up window closes": bool(closes)
        and all(low <= c <= high for c in closes),
        "button stops speech": report["button"].get("stop_s") is not None
        and report["button"]["stop_s"] <= PASS["button_stop_s"],
        "muted wake opens nothing": not report["muted"]["wake_opened_mic_while_muted"],
        "held turn survives a pause": not report["mid_sentence"][
            "held_turn_split_by_the_pause"
        ],
    }
    wake = [t for t in turns if t.name == "wake request"]
    return {
        "passed": all(checks.values()),
        "checks": checks,
        "wake_word_heard": f"{sum(t.started for t in wake)} of {len(wake)}",
        "speech_end_to_thinking_median_s": statistics.median(ends) if ends else None,
        "speech_end_to_reply_audio_median_s": statistics.median(
            [
                t.speech_end_to_reply_audio_s
                for t in turns
                if t.speech_end_to_reply_audio_s
            ]
        )
        if any(t.speech_end_to_reply_audio_s for t in turns)
        else None,
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("port")
    parser.add_argument("clips", type=Path)
    parser.add_argument("--voices", default="Bella,Daniel,River")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    board = Board(args.port)
    run = Run(board, args.clips)
    voices = args.voices.split(",")
    try:
        time.sleep(1.0)
        echo_start = time.monotonic()
        board.send("e")
        board.wait_for("slate.echo: done", echo_start, 15.0)
        report = {
            "echo": echo_report(board.since(echo_start)),
            "turns": [],
            "window_close_s": [],
        }
        for voice in voices:
            for turn in run.conversation(voice):
                report["turns"].append(asdict(turn))
                print(f"slate.turn.test: {turn}", flush=True)
            report["window_close_s"].append(run.window_close())
        report["mid_sentence"] = run.mid_sentence(voices[0])
        report["button"] = run.button_stop(voices[0])
        report["muted"] = run.muted_wake(voices[0])
        report.update(verdict(report))
        report["criteria"] = PASS
    finally:
        board.close()
    text = json.dumps(report, indent=1)
    print(text)
    if args.out:
        args.out.write_text(text + "\n")


if __name__ == "__main__":
    main()
