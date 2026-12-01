import argparse
import json
import random
import statistics
import wave
from pathlib import Path

import numpy as np
from slate.turns import Event, Machine, State
from slate.wake import EndpointAction, Endpointer, level_db

RATE = 16_000
HOP = 160
FRAME = 320
LEAD_S = 1.5
TAIL_S = 6.0
WAKE_FLOOR_DOWN = 0.2
WAKE_FLOOR_UP = 0.002


def read(path: Path) -> np.ndarray:
    with wave.open(str(path)) as clip:
        if clip.getframerate() != RATE or clip.getnchannels() != 1:
            raise ValueError(f"slate.turn_eval: {path} must be 16 kHz mono")
        return np.frombuffer(clip.readframes(clip.getnframes()), dtype="<i2")


def noise_run(noise: np.ndarray, seconds: float, rng: random.Random) -> np.ndarray:
    need = int(seconds * RATE)
    out = []
    while sum(len(part) for part in out) < need:
        start = rng.randrange(0, len(noise) // 2)
        out.append(noise[start:])
    return np.concatenate(out)[:need]


def levels(samples: np.ndarray, size: int) -> list[float]:
    return [
        level_db(samples[i : i + size].astype(float))
        for i in range(0, len(samples) - size + 1, size)
    ]


def speech_end(samples: np.ndarray, threshold: float) -> float:
    hops = levels(samples, HOP)
    loud = [i for i, level in enumerate(hops) if level >= threshold]
    if not loud:
        raise ValueError("slate.turn_eval: clip has no speech above the room")
    return (loud[-1] + 1) * HOP / RATE


def wake_floor(lead: np.ndarray) -> float:
    floor = None
    for level in levels(lead, HOP):
        if floor is None:
            floor = level
        elif level < floor:
            floor += WAKE_FLOOR_DOWN * (level - floor)
        else:
            floor += WAKE_FLOOR_UP * (level - floor)
    return float(floor)


def before(signal: np.ndarray, start: int, floor: float) -> float | None:
    endpointer = Endpointer()
    endpointer.start(floor)
    for index, level in enumerate(levels(signal[start:], HOP)):
        action = endpointer.step(level)
        if action is EndpointAction.FINISH:
            return (start + (index + 1) * HOP) / RATE
        if action is EndpointAction.ABANDON:
            return None
    return None


def after(
    signal: np.ndarray, start: int, floor: float, hint_at: float | None
) -> float | None:
    machine = Machine()
    machine.seed_floor(floor)
    machine.event(Event.WAKE, 0)
    hinted = False
    for index, level in enumerate(levels(signal[start:], FRAME)):
        now = (index + 1) * FRAME * 1000 // RATE
        seconds = (start + (index + 1) * FRAME) / RATE
        if hint_at is not None and not hinted and seconds >= hint_at:
            machine.event(Event.HINT_DONE, now)
            hinted = True
        machine.audio(level, now)
        machine.tick(now)
        if machine.state == State.THINKING:
            return seconds
        if machine.state != State.LISTENING:
            return None
    return None


def summarize(values: list[float | None]) -> dict:
    done = [v for v in values if v is not None]
    return {
        "ended": len(done),
        "hung_or_lost": len(values) - len(done),
        "median_ms": round(statistics.median(done) * 1000) if done else None,
        "p90_ms": round(float(np.percentile(done, 90)) * 1000) if done else None,
        "max_ms": round(max(done) * 1000) if done else None,
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("capture", type=Path)
    parser.add_argument("--trials", type=int, default=10)
    parser.add_argument("--hint-delay", type=float, default=0.6)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    rng = random.Random(7)
    noise = read(args.capture / "board_noise.wav")
    noise_levels = levels(noise, HOP)
    threshold = float(np.percentile(noise_levels, 95)) + 6.0
    clips = sorted(args.capture.glob("wake_*.wav")) + sorted(
        args.capture.glob("decoy_*.wav")
    )
    results = {"before": [], "after_no_hint": [], "after_done_hint": []}
    for path in clips:
        clip = read(path)
        for _ in range(args.trials):
            lead = noise_run(noise, LEAD_S, rng)
            tail = noise_run(noise, TAIL_S, rng)
            signal = np.concatenate([lead, clip, tail])
            start = len(lead)
            end = (start / RATE) + speech_end(clip, threshold)
            floor = wake_floor(lead)
            old = before(signal, start, floor)
            new = after(signal, start, floor, None)
            hinted = after(signal, start, floor, end + args.hint_delay)
            results["before"].append(None if old is None else old - end)
            results["after_no_hint"].append(None if new is None else new - end)
            results["after_done_hint"].append(None if hinted is None else hinted - end)
    report = {
        "clips": len(clips),
        "trials_per_clip": args.trials,
        "room_p95_db": round(threshold - 6.0, 1),
        "speech_end_threshold_db": round(threshold, 1),
        "hint_delay_s": args.hint_delay,
        **{name: summarize(values) for name, values in results.items()},
    }
    text = json.dumps(report, indent=1)
    print(text)
    if args.out:
        args.out.write_text(text + "\n")


if __name__ == "__main__":
    main()
