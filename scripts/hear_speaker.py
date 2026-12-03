import argparse
import subprocess
import tempfile
import threading
import time
import wave
from pathlib import Path

import numpy as np
import serial

TONE_HZ = 440
RATE = 48000
SECONDS = 3.0
TONE_AT = 1.0
TONE_LONG = 0.5
PASS_DB = 10.0


def record(path: Path, device: str) -> subprocess.Popen:
    return subprocess.Popen(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "avfoundation",
            "-i",
            f":{device}",
            "-t",
            str(SECONDS),
            "-ac",
            "1",
            "-ar",
            str(RATE),
            str(path),
        ]
    )


def band_db(samples: np.ndarray, hz: float) -> float:
    window = samples * np.hanning(len(samples))
    spectrum = np.abs(np.fft.rfft(window))
    freqs = np.fft.rfftfreq(len(samples), 1 / RATE)
    near = (freqs > hz - 15) & (freqs < hz + 15)
    return float(20 * np.log10(spectrum[near].max() + 1e-9))


def judge(samples: np.ndarray) -> tuple[float, float, float]:
    start = int((TONE_AT + 0.1) * RATE)
    tone = samples[start : start + int((TONE_LONG - 0.2) * RATE)]
    quiet = samples[: int(0.6 * RATE)][: len(tone)]
    on, off = band_db(tone, TONE_HZ), band_db(quiet, TONE_HZ)
    harmonic = band_db(tone, 2 * TONE_HZ) - on
    return on - off, on, harmonic


def main() -> None:
    parser = argparse.ArgumentParser(prog="hear_speaker")
    parser.add_argument("--port", default="/dev/cu.usbmodem101")
    parser.add_argument("--mic", default="1", help="avfoundation audio input index")
    parser.add_argument("--keep", type=Path, help="save the recording here")
    args = parser.parse_args()
    path = args.keep or Path(tempfile.mkstemp(suffix=".wav")[1])
    link = serial.Serial(args.port, 921600, timeout=0.1)
    lines: list[str] = []
    stop = threading.Event()

    def drain() -> None:
        while not stop.is_set():
            chunk = link.read(4096).decode("utf8", "replace")
            lines.extend(line for line in chunk.splitlines() if "speaker" in line)

    reader = threading.Thread(target=drain, daemon=True)
    reader.start()
    recorder = record(path, args.mic)
    time.sleep(TONE_AT)
    link.write(b"t")
    recorder.wait(timeout=SECONDS + 10)
    stop.set()
    reader.join(1)
    link.close()
    with wave.open(str(path)) as audio:
        samples = np.frombuffer(audio.readframes(audio.getnframes()), np.int16)
    above, level, harmonic = judge(samples.astype(np.float64))
    print(
        f"hear_speaker: 440 Hz is {above:.1f} dB above the room during the tone "
        f"(peak {level:.1f} dB, second harmonic {harmonic:+.1f} dB vs the tone)"
    )
    for line in lines:
        print(f"board: {line.strip()}")
    print(f"hear_speaker: recording {path}")
    if above < PASS_DB:
        raise SystemExit(
            f"hear_speaker: FAIL, the Mac heard no tone {PASS_DB:g} dB over the room: "
            "check the speaker lead, SD_MODE on GPIO16 and the amp's supply"
        )
    print("hear_speaker: PASS, the Mac heard the board's tone")


if __name__ == "__main__":
    main()
