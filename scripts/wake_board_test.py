import argparse
import json
import random
import re
import subprocess
import sys
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

import serial

BAUD = 921600
ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CLIPS = ROOT / "tests/wake_clips/manifest.json"
HEARD = "slate.wake: heard hey slate"
SCORE = re.compile(r"slate\.wake\.score: ([0-9.]+)")
STATE = re.compile(r"slate\.state: (\d)")
PERF = re.compile(
    r"slate\.wake\.perf: .*cpu=([0-9.]+)%.*dropped=(\d+).*internal_free=(\d+)"
)
SCREEN_PERF = re.compile(
    r"slate\.perf: render_us=(\d+)/\d+ spi_us=(\d+)/\d+.*heap_internal_free=(\d+)"
)
LINK_FAULTS = (
    "slate.net: down",
    "slate.cloud: disconnected",
    "slate.cloud.error:",
    "slate.cloud: audio send failed",
    "slate.cloud: microphone backpressure",
    "slate.cloud: audio queue full",
    "slate.cloud: opus encode failed",
)

WAKE_VOICES = [
    "Alice",
    "Bill",
    "Charlie",
    "Daniel",
    "Eric",
    "Jessica",
    "River",
    "Sarah",
]
WAKE_VARIANTS = ["plain", "delivery", "command"]

SAY_WAKE_VOICES = [
    "Samantha",
    "Daniel",
    "Karen",
    "Moira",
    "Rishi",
    "Tessa",
    "Aman",
    "Tara",
    "Reed (English (US))",
    "Flo (English (US))",
    "Eddy (English (UK))",
    "Grandpa (English (US))",
]
WAKE_RATES = [165, 200]

DECOYS = [
    "hey slay",
    "hey Kate",
    "hey state",
    "hey plate",
    "hey late",
    "hey Nate",
    "hey sleigh",
    "hey Siri",
    "hey Google",
    "Alexa",
    "slate",
    "clean slate",
    "today's date",
    "what's the date",
    "hey there",
    "hey great",
    "hey eight",
    "stay late",
    "hello slate",
    "hey skate",
]
DECOY_VOICES = ["Samantha", "Daniel"]
TALK = [
    "The weather today looks clear with a light breeze from the west.",
    "Could you remind me to call my sister after dinner tonight?",
    "We should leave a little early because traffic gets heavy on the bridge.",
    "The library closes at eight, so return the books before then.",
    "I think the meeting moved to Thursday afternoon at three.",
    "Grab some milk, eggs, and bread on the way home please.",
    "That movie was longer than I expected but the ending was great.",
    "Let me know when the package arrives at the front desk.",
]
PASS = {
    "wake_detected_at_least": 0.75,
    "decoys_accepted_at_most": 0.05,
    "never_accepted": ["hey Siri", "hey Google", "Alexa", "today's date", "hey there"],
    "talk_false_accepts_at_most": 0,
    "turns_started": 3,
    "turn_start_seconds": 1.5,
    "turn_end_seconds": 3.0,
    "muted_detections_at_most": 0,
    "wake_cpu_percent_below": 20.0,
    "dropped_hops_at_most": 0,
    "idle_frame_avg_us_at_most": 30303,
    "wake_frame_slowdown_ratio_at_most": 1.35,
    "internal_free_bytes_at_least": 32768,
    "link_and_audio_faults_at_most": 0,
}


@dataclass
class Trial:
    kind: str
    text: str
    voice: str
    rate: int = 0
    heard: bool = False
    score: float = 0.0
    started: float = 0.0
    ended: float = 0.0
    file: str = ""
    variant: str = "plain"


@dataclass
class Turn:
    voice: str
    listen_after_wake: float | None = None
    ended_after_speech: float | None = None
    mic_before_listen: bool = False
    states: list[int] = field(default_factory=list)


class Board:
    def __init__(self, port: str) -> None:
        self.link = serial.Serial()
        self.link.port = port
        self.link.baudrate = BAUD
        self.link.timeout = 0.1
        self.link.dtr = False
        self.link.rts = False
        self.link.open()
        self.lines: list[tuple[float, str]] = []
        self.lock = threading.Lock()
        self.running = True
        self.thread = threading.Thread(target=self.read, daemon=True)
        self.thread.start()

    def read(self) -> None:
        buffer = b""
        while self.running:
            buffer += self.link.read(4096)
            *complete, buffer = buffer.split(b"\n")
            now = time.monotonic()
            with self.lock:
                for raw in complete:
                    line = raw.decode(errors="replace").rstrip("\r")
                    self.lines.append((now, line))
                    if "slate.wake" in line or "slate.state" in line:
                        print(f"  board: {line}", flush=True)

    def send(self, key: str) -> None:
        self.link.write(key.encode())

    def since(self, start: float) -> list[tuple[float, str]]:
        with self.lock:
            return [(t, line) for t, line in self.lines if t >= start]

    def wait_for(self, pattern: str, start: float, seconds: float) -> str | None:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            for _, line in self.since(start):
                if pattern in line:
                    return line
            time.sleep(0.05)
        return None

    def wait_for_any(
        self, patterns: tuple[str, ...], start: float, seconds: float
    ) -> str | None:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            for _, line in self.since(start):
                if any(p in line for p in patterns):
                    return line
            time.sleep(0.05)
        return None

    def set_toggle(self, key: str, on_text: str, off_text: str, want: bool) -> None:
        for _ in range(3):
            start = time.monotonic()
            self.send(key)
            line = self.wait_for_any((on_text, off_text), start, 2.0)
            if line is None:
                raise SystemExit(
                    f"slate.wake.test: no answer to {key!r}; is this the wake image?"
                )
            if (on_text in line) == want:
                return
        raise SystemExit(f"slate.wake.test: could not set {key!r} to {want}")

    def close(self) -> None:
        self.running = False
        self.thread.join(timeout=1)
        self.link.close()


def say(text: str, voice: str, rate: int) -> tuple[float, float]:
    started = time.monotonic()
    subprocess.run(["say", "-v", voice, "-r", str(rate), text], check=True)
    return started, time.monotonic()


def play_clip(path: Path) -> tuple[float, float]:
    started = time.monotonic()
    subprocess.run(["afplay", str(path)], check=True)
    return started, time.monotonic()


def score_trial(trial: Trial, lines: list[tuple[float, str]], settle: float) -> Trial:
    window = [line for t, line in lines if trial.started <= t <= trial.ended + settle]
    trial.heard = any(HEARD in line for line in window)
    scores = [float(m.group(1)) for line in window if (m := SCORE.search(line))]
    trial.score = max(scores, default=0.0)
    return trial


def score_turn(turn: Turn, lines, wake_end: float, speech_end: float) -> Turn:
    listen_at = None
    transcribe_at = None
    mic_at = None
    for t, line in lines:
        if (m := STATE.search(line)) is not None:
            state = int(m.group(1))
            turn.states.append(state)
            if state == 1 and listen_at is None:
                listen_at = t
            if state == 3 and listen_at is not None and transcribe_at is None:
                transcribe_at = t
        if (
            "slate.wake: request ended after" in line
            and listen_at is not None
            and transcribe_at is None
        ):
            transcribe_at = t
        if line.startswith("slate.mic:") and mic_at is None:
            mic_at = t
    if listen_at is not None:
        turn.listen_after_wake = round(listen_at - wake_end, 2)
    if transcribe_at is not None:
        turn.ended_after_speech = round(transcribe_at - speech_end, 2)
    turn.mic_before_listen = mic_at is not None and (
        listen_at is None or mic_at < listen_at
    )
    return turn


def _percentile(values: list[int], q: float) -> int | None:
    if not values:
        return None
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((len(ordered) - 1) * q))))
    return ordered[idx]


def verdict(
    trials: list[Trial],
    talk_accepts: int,
    turns: list[Turn],
    muted: int,
    perf,
    screen_frames: list[int] | None = None,
    link_faults: int = 0,
    internal_free_min: int | None = None,
    wake_off_frames: list[int] | None = None,
    turn_frames: list[int] | None = None,
    link_fault_lines: list[str] | None = None,
) -> dict:
    wake = [t for t in trials if t.kind == "wake"]
    decoys = [t for t in trials if t.kind == "decoy"]
    detected = sum(t.heard for t in wake) / max(1, len(wake))
    accepted = sum(t.heard for t in decoys) / max(1, len(decoys))
    forbidden = sorted(
        {t.text for t in decoys if t.heard and t.text in PASS["never_accepted"]}
    )
    good_turns = [
        t
        for t in turns
        if t.listen_after_wake is not None
        and t.listen_after_wake <= PASS["turn_start_seconds"]
        and t.ended_after_speech is not None
        and t.ended_after_speech <= PASS["turn_end_seconds"]
        and not t.mic_before_listen
    ]
    cpu = max((p[0] for p in perf), default=None)
    dropped = sum(p[1] for p in perf)
    on_median = _percentile(screen_frames or [], 0.5)
    on_p95 = _percentile(screen_frames or [], 0.95)
    off_median = _percentile(wake_off_frames or [], 0.5)
    turn_max = max(turn_frames, default=None) if turn_frames else None
    if wake_off_frames is None:
        ratio_ok = True
    elif not wake_off_frames or on_median is None or off_median is None:
        ratio_ok = False
    else:
        limit = max(
            int(off_median * PASS["wake_frame_slowdown_ratio_at_most"]) + 3000,
            12000,
        )
        ratio_ok = on_median <= limit
    screen_ok = (
        True
        if screen_frames is None
        else (
            bool(screen_frames)
            and on_p95 is not None
            and on_p95 <= PASS["idle_frame_avg_us_at_most"]
            and ratio_ok
        )
    )
    internal_ok = (
        True
        if internal_free_min is None
        else internal_free_min >= PASS["internal_free_bytes_at_least"]
    )
    checks = {
        "wake word detected": detected >= PASS["wake_detected_at_least"],
        "decoys rejected": accepted <= PASS["decoys_accepted_at_most"]
        and not forbidden,
        "no false accepts during talk": talk_accepts
        <= PASS["talk_false_accepts_at_most"],
        "turns start and end on their own": len(good_turns) >= PASS["turns_started"],
        "mute blocks the wake word": muted <= PASS["muted_detections_at_most"],
        "wake task cpu and audio": cpu is not None
        and cpu < PASS["wake_cpu_percent_below"]
        and dropped <= PASS["dropped_hops_at_most"],
        "screen and wifi unaffected": screen_ok
        and internal_ok
        and link_faults <= PASS["link_and_audio_faults_at_most"],
    }
    return {
        "passed": all(checks.values()),
        "checks": checks,
        "wake_detection_rate": round(detected, 3),
        "decoy_accept_rate": round(accepted, 3),
        "forbidden_decoys_accepted": forbidden,
        "talk_false_accepts": talk_accepts,
        "good_turns": len(good_turns),
        "muted_detections": muted,
        "wake_cpu_percent_max": cpu,
        "dropped_hops": dropped,
        "wake_off_idle_frame_median_us": off_median,
        "wake_on_idle_frame_median_us": on_median,
        "wake_on_idle_frame_p95_us": on_p95,
        "turn_frame_avg_us_max": turn_max,
        "internal_free_bytes_min": internal_free_min,
        "link_and_audio_faults": link_faults,
        "link_fault_lines": link_fault_lines or [],
    }


def plan(
    seed: int,
    use_say: bool = False,
    clips_manifest: Path = DEFAULT_CLIPS,
) -> list[Trial]:
    if use_say:
        trials = [
            Trial("wake", "hey slate", v, r)
            for v in SAY_WAKE_VOICES
            for r in WAKE_RATES
        ]
        trials += [Trial("decoy", d, v, 185) for d in DECOYS for v in DECOY_VOICES]
    else:
        manifest = json.loads(clips_manifest.read_text())
        trials = [
            Trial(
                kind="wake",
                text=item["text"],
                voice=item["voice"],
                rate=0,
                file=item["file"],
                variant=item.get("variant", "plain"),
            )
            for item in manifest["wake"]
        ]
        trials += [
            Trial(
                kind="decoy",
                text=item["text"],
                voice=item["voice"],
                rate=0,
                file=item["file"],
                variant=item.get("variant", "plain"),
            )
            for item in manifest["decoys"]
        ]
    random.Random(seed).shuffle(trials)
    return trials


def run(args) -> dict:
    clips_dir = args.clips.parent
    manifest = None if args.say else json.loads(args.clips.read_text())
    board = Board(args.port)
    try:
        time.sleep(2.5)
        boot_lines = [line for _, line in board.since(0)]
        provisioned_boot = any(
            "slate.wifi:" in line
            or "slate.net: up" in line
            or "slate.cloud: connected" in line
            for line in boot_lines
        ) and not any("opening setup" in line for line in boot_lines)
        if provisioned_boot and not any(
            "slate.cloud: connected" in line for line in boot_lines
        ):
            board.wait_for("slate.cloud: connected", 0.0, 15.0)
        board.send("0")
        board.set_toggle("w", "slate.wake: on", "slate.wake: off", False)
        time.sleep(2.2)
        off_start = time.monotonic()
        time.sleep(4.5)
        off_end = time.monotonic()
        link_start = time.monotonic()
        board.set_toggle("w", "slate.wake: on", "slate.wake: off", True)
        board.set_toggle("q", "test mode on", "test mode off", True)
        board.send("0")
        time.sleep(2.2)
        run_start = time.monotonic()
        trials = plan(args.seed, use_say=args.say, clips_manifest=args.clips)
        mode_desc = "macOS say" if args.say else "Blob natural speech clips"
        print(
            f"slate.wake.test: {len(trials)} trials ({mode_desc}) in test mode",
            flush=True,
        )
        for i, trial in enumerate(trials):
            if args.say:
                trial.started, trial.ended = say(trial.text, trial.voice, trial.rate)
            else:
                trial.started, trial.ended = play_clip(clips_dir / trial.file)
            time.sleep(args.settle)
            score_trial(trial, board.since(trial.started), args.settle)
            mark = "heard" if trial.heard else "quiet"
            detail = f"{trial.rate}" if args.say else trial.variant
            print(
                f"  {i + 1}/{len(trials)} {trial.kind} {trial.text!r} {trial.voice} "
                f"{detail}: {mark} {trial.score:.2f}",
                flush=True,
            )
            time.sleep(1.0)

        talk_start = time.monotonic()
        if args.say:
            for sentence in TALK:
                for voice in DECOY_VOICES:
                    say(sentence, voice, 185)
        else:
            assert manifest is not None
            for item in manifest["talk"]:
                play_clip(clips_dir / item["file"])
        time.sleep(args.settle)
        talk_accepts = sum(HEARD in line for _, line in board.since(talk_start))
        idle_end = time.monotonic()
        print(
            f"slate.wake.test: {talk_accepts} false accepts in "
            f"{idle_end - talk_start:.0f} s of talk",
            flush=True,
        )
        board.send("2")
        time.sleep(1.5)
        mute_start = time.monotonic()
        if args.say:
            for voice in SAY_WAKE_VOICES[:3]:
                say("hey slate", voice, 185)
                time.sleep(2.0)
        else:
            assert manifest is not None
            plain_wakes = [w for w in manifest["wake"] if w.get("variant") == "plain"][
                :3
            ]
            for w in plain_wakes:
                play_clip(clips_dir / w["file"])
                time.sleep(2.0)
        muted = sum(HEARD in line for _, line in board.since(mute_start))
        board.send("0")
        time.sleep(1.5)
        board.set_toggle("q", "test mode on", "test mode off", False)
        turns = []
        if args.say:
            for voice in SAY_WAKE_VOICES[: args.turns]:
                start = time.monotonic()
                _, wake_end = say("hey slate", voice, 185)
                board.wait_for("slate.state: 1", start, 1.5)
                _, speech_end = say("what time is it right now?", voice, 185)
                time.sleep(4.0)
                board.send("0")
                time.sleep(args.turn_wait)
                turns.append(
                    score_turn(Turn(voice), board.since(start), wake_end, speech_end)
                )
                print(f"  turn {voice}: {asdict(turns[-1])}", flush=True)
        else:
            assert manifest is not None
            plain_by_voice = {
                w["voice"]: w for w in manifest["wake"] if w.get("variant") == "plain"
            }
            for q_item in manifest["turn_queries"][: args.turns]:
                voice = q_item["voice"]
                w_item = plain_by_voice[voice]
                start = time.monotonic()
                _, wake_end = play_clip(clips_dir / w_item["file"])
                board.wait_for("slate.state: 1", start, 1.5)
                _, speech_end = play_clip(clips_dir / q_item["file"])
                time.sleep(4.0)
                board.send("0")
                time.sleep(args.turn_wait)
                turns.append(
                    score_turn(Turn(voice), board.since(start), wake_end, speech_end)
                )
                print(f"  turn {voice}: {asdict(turns[-1])}", flush=True)
        board.send("0")
        run_lines = board.since(run_start)
        perf_matches = [m for _, line in run_lines if (m := PERF.search(line))]
        perf = [(float(m.group(1)), int(m.group(2))) for m in perf_matches]
        off_screen_matches = [
            m
            for t, line in board.since(off_start)
            if t <= off_end and (m := SCREEN_PERF.search(line))
        ]
        wake_off_frames = [
            int(m.group(1)) + int(m.group(2)) for m in off_screen_matches
        ]
        idle_screen_matches = [
            m
            for t, line in run_lines
            if t <= idle_end and (m := SCREEN_PERF.search(line))
        ]
        screen_frames = [int(m.group(1)) + int(m.group(2)) for m in idle_screen_matches]
        turn_screen_matches = [
            m
            for t, line in run_lines
            if t > idle_end and (m := SCREEN_PERF.search(line))
        ]
        turn_frames = [int(m.group(1)) + int(m.group(2)) for m in turn_screen_matches]
        all_screen_matches = [
            *off_screen_matches,
            *idle_screen_matches,
            *turn_screen_matches,
        ]
        internal_samples = [int(m.group(3)) for m in perf_matches] + [
            int(m.group(3)) for m in all_screen_matches
        ]
        internal_free_min = min(internal_samples, default=None)
        fault_lines = [
            line
            for _, line in board.since(link_start)
            if any(fault in line for fault in LINK_FAULTS)
        ]
        result = verdict(
            trials,
            talk_accepts,
            turns,
            muted,
            perf,
            screen_frames=screen_frames,
            link_faults=len(fault_lines),
            internal_free_min=internal_free_min,
            wake_off_frames=wake_off_frames,
            turn_frames=turn_frames,
            link_fault_lines=fault_lines,
        )
        result["trials"] = [asdict(t) for t in trials]
        result["turns"] = [asdict(t) for t in turns]
        result["criteria"] = PASS
        return result
    finally:
        board.close()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Play natural hey slate and decoy clips aloud and score the board."
    )
    parser.add_argument("--port", default="/dev/cu.usbmodem101")
    parser.add_argument("--seed", type=int, default=4)
    parser.add_argument("--settle", type=float, default=1.6)
    parser.add_argument("--turns", type=int, default=3)
    parser.add_argument("--turn-wait", type=float, default=6.0)
    parser.add_argument("--clips", type=Path, default=DEFAULT_CLIPS)
    parser.add_argument("--say", action="store_true")
    parser.add_argument(
        "--output", type=Path, default=Path(".local/wake-board-test.json")
    )
    args = parser.parse_args()
    result = run(args)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=1) + "\n")
    print(
        json.dumps(
            {k: v for k, v in result.items() if k not in ("trials", "turns")}, indent=1
        )
    )
    sys.exit(0 if result["passed"] else 1)


if __name__ == "__main__":
    main()
