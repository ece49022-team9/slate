import subprocess
import tempfile
import wave
from dataclasses import dataclass
from pathlib import Path

import numpy as np

VOICES = [
    "Samantha",
    "Daniel",
    "Karen",
    "Moira",
    "Rishi",
    "Tessa",
    "Aman",
    "Tara",
    "Eddy (English (US))",
    "Eddy (English (UK))",
    "Flo (English (US))",
    "Flo (English (UK))",
    "Grandma (English (US))",
    "Grandma (English (UK))",
    "Grandpa (English (US))",
    "Grandpa (English (UK))",
    "Reed (English (US))",
    "Reed (English (UK))",
    "Rocko (English (US))",
    "Rocko (English (UK))",
    "Sandy (English (US))",
    "Sandy (English (UK))",
    "Shelley (English (US))",
    "Shelley (English (UK))",
]
RATES = [150, 185, 220]
WAKE = ["hey slate", "Hey Slate.", "hey, slate"]
DECOYS = [
    "hey slay",
    "hey sleigh",
    "hey Kate",
    "hey Nate",
    "hey late",
    "hey plate",
    "hey state",
    "hey Slade",
    "hey sleet",
    "hey Siri",
    "hey Google",
    "Alexa",
    "hey Jarvis",
    "hey there",
    "hey great",
    "hey eight",
    "hey date",
    "hey skate",
    "hey straight",
    "slate",
    "clean slate",
    "blank slate",
    "today's date",
    "what's the date",
    "stay late",
    "hey",
    "hey Sage",
    "hello slate",
    "I have to stay late today",
    "the slate roof needs work",
]
SENTENCES = [
    "The weather today looks clear with a light breeze from the west.",
    "Could you remind me to call my sister after dinner tonight?",
    "We should leave a little early because traffic gets heavy on the bridge.",
    "The library closes at eight, so return the books before then.",
    "I think the meeting moved to Thursday afternoon at three.",
    "Grab some milk, eggs, and bread on the way home please.",
    "That movie was longer than I expected but the ending was great.",
    "Let me know when the package arrives at the front desk.",
]


@dataclass(frozen=True)
class Clip:
    text: str
    voice: str
    rate: int
    wake: bool
    samples: np.ndarray


def speak(text: str, voice: str, rate: int, work: Path) -> np.ndarray:
    path = work / "clip.wav"
    subprocess.run(
        [
            "say",
            "-v",
            voice,
            "-r",
            str(rate),
            "-o",
            str(path),
            "--file-format=WAVE",
            "--data-format=LEI16@16000",
            text,
        ],
        check=True,
    )
    with wave.open(str(path)) as clip:
        return np.frombuffer(clip.readframes(clip.getnframes()), dtype=np.int16).copy()


def installed_voices() -> set[str]:
    listing = subprocess.run(
        ["say", "-v", "?"], capture_output=True, text=True, check=True
    )
    names = set()
    for line in listing.stdout.splitlines():
        name = line.split("#")[0].rsplit(None, 1)[0].strip()
        names.add(name)
    return names


def suite(voices: list[str], rates: list[int], decoys: list[str]) -> list[Clip]:
    available = installed_voices()
    missing = [v for v in voices if v not in available]
    if missing:
        raise SystemExit(f"slate.wake: say voices not installed: {', '.join(missing)}")
    clips = []
    with tempfile.TemporaryDirectory(prefix="slate-wake-suite-") as work:
        for voice in voices:
            for rate in rates:
                for text in WAKE:
                    samples = speak(text, voice, rate, Path(work))
                    clips.append(Clip(text, voice, rate, True, samples))
                for text in decoys:
                    samples = speak(text, voice, rate, Path(work))
                    clips.append(Clip(text, voice, rate, False, samples))
    return clips


def babble(voices: list[str], seconds: float, seed: int) -> np.ndarray:
    rng = np.random.default_rng(seed)
    parts = []
    with tempfile.TemporaryDirectory(prefix="slate-wake-babble-") as work:
        for voice in voices[:6]:
            for sentence in SENTENCES:
                parts.append(speak(sentence, voice, 185, Path(work)).astype(np.float32))
    total = int(seconds * 16000)
    mix = np.zeros(total, dtype=np.float32)
    for _ in range(3):
        stream = np.concatenate([parts[i] for i in rng.permutation(len(parts))])
        reps = int(np.ceil(total / len(stream)))
        stream = np.tile(stream, reps)[:total]
        mix += np.roll(stream, int(rng.integers(0, total)))
    return mix
