import argparse
import json
import time
import wave
from collections import defaultdict
from pathlib import Path

import numpy as np
from ai_edge_litert.interpreter import Interpreter
from pymicro_features import MicroFrontend
from slate.wake import WakeDetector, WakeSettings, quantize
from wake_suite import DECOYS, RATES, VOICES, Clip, babble, suite

ROOT = Path(__file__).resolve().parents[1]
SCALE = 0.0390625
LEAD_S = 1.5
TAIL_S = 1.0


class Model:
    def __init__(self, path: Path) -> None:
        self.interpreter = Interpreter(model_path=str(path))
        self.interpreter.allocate_tensors()
        self.input = self.interpreter.get_input_details()[0]
        self.output = self.interpreter.get_output_details()[0]
        self.stride = int(self.input["shape"][1])

    def probabilities(self, samples: np.ndarray) -> list[int]:
        self.interpreter.reset_all_variables()
        frontend = MicroFrontend()
        data = samples.astype("<i2").tobytes()
        window = np.zeros((1, self.stride, 40), dtype=np.int8)
        step = 0
        out = []
        for at in range(0, len(data) - 320 + 1, 320):
            result = frontend.process_samples(data[at : at + 320])
            if not result.features:
                continue
            raw = [round(v / SCALE) for v in result.features]
            window[0, step] = [quantize(v) for v in raw]
            step += 1
            if step == self.stride:
                step = 0
                self.interpreter.set_tensor(self.input["index"], window)
                self.interpreter.invoke()
                out.append(int(self.interpreter.get_tensor(self.output["index"])[0][0]))
            else:
                out.append(-1)
        return out


def detections(probabilities: list[int], settings: WakeSettings) -> int:
    detector = WakeDetector(settings)
    count = 0
    for value in probabilities:
        inferred = value >= 0
        count += detector.step(inferred, value if inferred else 0)
    return count


def peak(probabilities: list[int], window: int) -> int:
    recent = [0] * window
    best = 0
    index = 0
    for value in probabilities:
        if value < 0:
            continue
        index = (index + 1) % window
        recent[index] = value
        best = max(best, sum(recent) // window)
    return best


def place(samples: np.ndarray, rng: np.random.Generator) -> np.ndarray:
    lead = np.zeros(int(LEAD_S * 16000), dtype=np.float32)
    tail = np.zeros(int(TAIL_S * 16000), dtype=np.float32)
    clip = np.concatenate([lead, samples.astype(np.float32), tail])
    return clip + rng.normal(0, 3.0, clip.size).astype(np.float32)


def mix(
    clip: np.ndarray, noise: np.ndarray | None, snr_db: float | None, at: int
) -> np.ndarray:
    if noise is None or snr_db is None:
        return np.clip(clip, -32768, 32767).astype(np.int16)
    segment = np.resize(np.roll(noise, -at), clip.size)
    speech = np.sqrt(np.mean(clip**2)) + 1e-9
    level = np.sqrt(np.mean(segment**2)) + 1e-9
    scaled = segment * (speech / level) / (10 ** (snr_db / 20))
    return np.clip(clip + scaled, -32768, 32767).astype(np.int16)


def gain(samples: np.ndarray, db: float) -> np.ndarray:
    return np.clip(samples.astype(np.float32) * 10 ** (db / 20), -32768, 32767).astype(
        np.int16
    )


def load_dir(directory: Path, wake: bool) -> list[Clip]:
    clips = []
    for path in sorted(directory.rglob("*.wav")):
        with wave.open(str(path)) as handle:
            samples = np.frombuffer(
                handle.readframes(handle.getnframes()), dtype=np.int16
            )
        clips.append(Clip(path.stem, path.parent.name, 0, wake, samples.copy()))
    return clips


def evaluate(
    model: Model, clips: list[Clip], conditions, cutoffs, window: int, seed: int
):
    rng = np.random.default_rng(seed)
    rows = []
    for name, noise, snr, level in conditions:
        for i, clip in enumerate(clips):
            placed = place(clip.samples, rng)
            audio = gain(mix(placed, noise, snr, i * 7919), level)
            probs = model.probabilities(audio)
            rows.append(
                {
                    "condition": name,
                    "text": clip.text,
                    "voice": clip.voice,
                    "rate": clip.rate,
                    "wake": clip.wake,
                    "peak": peak(probs, window),
                    "detections": {
                        c: detections(probs, WakeSettings(c, window, 100))
                        for c in cutoffs
                    },
                }
            )
    return rows


def summarize(rows, cutoffs):
    summary = {}
    for cutoff in cutoffs:
        by = defaultdict(lambda: {"wake": 0, "missed": 0, "decoy": 0, "accepted": 0})
        for row in rows:
            for key in (row["condition"], "all"):
                bucket = by[key]
                fired = row["detections"][cutoff] > 0
                if row["wake"]:
                    bucket["wake"] += 1
                    bucket["missed"] += not fired
                else:
                    bucket["decoy"] += 1
                    bucket["accepted"] += fired
        summary[cutoff] = {
            key: {
                "false_reject_rate": round(b["missed"] / max(1, b["wake"]), 4),
                "decoy_accept_rate": round(b["accepted"] / max(1, b["decoy"]), 4),
                **b,
            }
            for key, b in by.items()
        }
    return summary


def per_voice(rows, cutoff):
    misses = defaultdict(lambda: [0, 0])
    accepts = defaultdict(int)
    for row in rows:
        fired = row["detections"][cutoff] > 0
        if row["wake"]:
            misses[row["voice"]][0] += 1
            misses[row["voice"]][1] += not fired
        elif fired:
            accepts[row["text"]] += 1
    return {k: f"{v[1]}/{v[0]}" for k, v in misses.items() if v[1]}, dict(accepts)


def ambient(model: Model, directory: Path, cutoffs, window: int):
    seconds = 0.0
    counts = {c: 0 for c in cutoffs}
    for path in sorted(directory.rglob("*.wav")):
        with wave.open(str(path)) as handle:
            samples = np.frombuffer(
                handle.readframes(handle.getnframes()), dtype=np.int16
            )
        seconds += len(samples) / 16000
        probs = model.probabilities(samples)
        for c in cutoffs:
            counts[c] += detections(probs, WakeSettings(c, window, 100))
    hours = seconds / 3600
    return {
        "hours": round(hours, 3),
        "false_accepts": counts,
        "per_hour": {c: round(n / max(hours, 1e-9), 3) for c, n in counts.items()},
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--model", type=Path, default=ROOT / "firmware/wake/hey_slate.tflite"
    )
    parser.add_argument(
        "--manifest", type=Path, default=ROOT / "firmware/wake/hey_slate.json"
    )
    parser.add_argument("--say", action="store_true")
    parser.add_argument("--positives", type=Path)
    parser.add_argument("--negatives", type=Path)
    parser.add_argument("--ambient", type=Path)
    parser.add_argument("--voices", type=int, default=len(VOICES))
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    manifest = json.loads(args.manifest.read_text())
    window = manifest["sliding_window_size"]
    chosen = manifest["probability_cutoff"]
    cutoffs = sorted({chosen, 200, 220, 230, 240, 245, 250, 252})
    model = Model(args.model)
    started = time.time()
    clips: list[Clip] = []
    if args.say:
        clips += suite(VOICES[: args.voices], RATES, DECOYS)
    if args.positives:
        clips += load_dir(args.positives, True)
    if args.negatives:
        clips += load_dir(args.negatives, False)
    report: dict = {"model": str(args.model), "cutoff": chosen, "window": window}
    if clips:
        noise = babble(VOICES, 120, 7) if args.say else None
        conditions = [
            ("clean", None, None, 0.0),
            ("quiet, 20 dB lower", None, None, -20.0),
        ]
        if noise is not None:
            conditions += [
                ("babble 10 dB", noise, 10.0, 0.0),
                ("babble 5 dB", noise, 5.0, 0.0),
            ]
        rows = evaluate(model, clips, conditions, cutoffs, window, 11)
        report["clips"] = {
            "wake": sum(c.wake for c in clips),
            "decoys": sum(not c.wake for c in clips),
        }
        report["summary"] = summarize(rows, cutoffs)
        missed, accepted = per_voice(rows, chosen)
        report["missed_by_voice"] = missed
        report["accepted_decoys"] = accepted
        report["decoy_peaks"] = sorted(
            (
                {"text": r["text"], "voice": r["voice"], "peak": r["peak"]}
                for r in rows
                if not r["wake"]
            ),
            key=lambda r: -r["peak"],
        )[:15]
    if args.ambient:
        report["ambient"] = ambient(model, args.ambient, cutoffs, window)
    report["seconds"] = round(time.time() - started, 1)
    text = json.dumps(report, indent=1)
    if args.output:
        args.output.write_text(text + "\n")
    print(text)


if __name__ == "__main__":
    main()
