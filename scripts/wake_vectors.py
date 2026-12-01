import argparse
import base64
import json
import subprocess
import tempfile
import wave
from pathlib import Path

import numpy as np
from pymicro_features import MicroFrontend

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "tests/vectors/wake_frontend.json"
SCALE = 0.0390625


def synthetic() -> np.ndarray:
    rng = np.random.default_rng(20261130)
    t = np.arange(16000) / 16000
    sweep = np.sin(2 * np.pi * (200 + 3000 * t) * t)
    envelope = np.clip(np.sin(np.pi * t * 3), 0, None)
    noise = rng.normal(0, 0.02, t.size)
    signal = (0.3 * sweep * envelope + noise) * 32767
    return np.clip(signal, -32768, 32767).astype(np.int16)


def spoken(text: str, voice: str) -> np.ndarray:
    with tempfile.TemporaryDirectory(prefix="slate-wake-vectors-") as work:
        path = Path(work) / "clip.wav"
        subprocess.run(
            [
                "say",
                "-v",
                voice,
                "-o",
                str(path),
                "--file-format=WAVE",
                "--data-format=LEI16@16000",
                text,
            ],
            check=True,
        )
        with wave.open(str(path)) as clip:
            return np.frombuffer(clip.readframes(clip.getnframes()), dtype=np.int16)


def features(samples: np.ndarray) -> list[list[int]]:
    frontend = MicroFrontend()
    rows = []
    data = samples.tobytes()
    for at in range(0, len(data) - 320 + 1, 320):
        result = frontend.process_samples(data[at : at + 320])
        if result.features:
            rows.append([round(value / SCALE) for value in result.features])
    return rows


def case(name: str, samples: np.ndarray) -> dict:
    return {
        "name": name,
        "samples": base64.b64encode(samples.astype("<i2").tobytes()).decode(),
        "features": features(samples),
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=OUTPUT)
    args = parser.parse_args()
    cases = [
        case("synthetic sweep with noise", synthetic()),
        case("hey slate, Samantha", spoken("hey slate", "Samantha")),
        case("hey Kate, Daniel", spoken("hey Kate", "Daniel")),
    ]
    args.output.write_text(json.dumps({"cases": cases}, indent=1) + "\n")
    print(f"slate.wake: wrote {len(cases)} frontend cases to {args.output}")


if __name__ == "__main__":
    main()
