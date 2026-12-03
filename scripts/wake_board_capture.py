import argparse
import json
import math
import subprocess
import tempfile
import threading
import time
import wave
from pathlib import Path

import numpy as np
import serial

BAUD = 921600
RATE = 16000
SWEEP_F1 = 80.0
SWEEP_F2 = 7900.0
SWEEP_SECONDS = 3.0
WAKE_CLIPS = [
    ("Samantha", 165),
    ("Samantha", 200),
    ("Daniel", 165),
    ("Karen", 165),
    ("Karen", 200),
    ("Moira", 165),
    ("Rishi", 185),
    ("Tessa", 165),
    ("Aman", 165),
    ("Aman", 200),
    ("Tara", 165),
    ("Reed (English (US))", 165),
    ("Reed (English (US))", 200),
    ("Flo (English (US))", 185),
    ("Eddy (English (UK))", 185),
    ("Grandpa (English (US))", 165),
]
DECOY_CLIPS = [
    ("hey slay", "Samantha", 185),
    ("hey slay", "Daniel", 185),
    ("hey sleigh", "Samantha", 185),
    ("hey plate", "Daniel", 185),
    ("hey Kate", "Samantha", 185),
    ("hey Siri", "Samantha", 185),
    ("slate", "Daniel", 185),
    ("today's date", "Samantha", 185),
]
BANDS = [
    (125, 250),
    (250, 500),
    (500, 1000),
    (1000, 2000),
    (2000, 4000),
    (4000, 6000),
    (6000, 7500),
]


class FrameParser:
    def __init__(self) -> None:
        self.buffer = bytearray()
        self.text = bytearray()
        self.lines: list[tuple[float, str]] = []
        self.audio: list[bytes] = []

    def feed(self, data: bytes, now: float) -> None:
        buf = self.buffer
        buf += data
        while buf:
            if buf[0] == 0:
                if len(buf) < 3:
                    return
                size = buf[1] | (buf[2] << 8)
                if len(buf) < 3 + size:
                    return
                self.audio.append(bytes(buf[3 : 3 + size]))
                del buf[: 3 + size]
                continue
            stops = [i for i in (buf.find(0), buf.find(b"\n")) if i >= 0]
            end = min(stops, default=len(buf))
            self.text += buf[:end]
            del buf[:end]
            if buf[:1] == b"\n":
                del buf[:1]
                line = self.text.decode(errors="replace").rstrip("\r")
                self.lines.append((now, line))
                self.text.clear()


def make_sweep(
    seconds: float = SWEEP_SECONDS,
    rate: int = RATE,
    f1: float = SWEEP_F1,
    f2: float = SWEEP_F2,
    amplitude: float = 0.35,
) -> tuple[np.ndarray, np.ndarray]:
    n = int(round(seconds * rate))
    t = np.arange(n, dtype=np.float64) / rate
    ratio = math.log(f2 / f1)
    span = seconds / ratio
    phase = 2.0 * math.pi * f1 * span * (np.exp(t / span) - 1.0)
    sweep = amplitude * np.sin(phase)
    fade = min(int(0.015 * rate), n // 20)
    if fade > 0:
        ramp = 0.5 * (1.0 - np.cos(np.pi * np.arange(fade) / fade))
        sweep[:fade] *= ramp
        sweep[-fade:] *= ramp[::-1]
    inv = sweep[::-1] * np.exp(-t / span)
    nfft = 1 << (2 * n - 1).bit_length()
    peak = float(
        np.max(np.abs(np.fft.irfft(np.fft.rfft(sweep, nfft) * np.fft.rfft(inv, nfft))))
    )
    if peak > 0:
        inv /= peak
    return sweep.astype(np.float32), inv.astype(np.float32)


def deconvolve_rir(
    recorded: np.ndarray,
    inverse: np.ndarray,
    rate: int = RATE,
    pre_ms: float = 10.0,
    length_ms: float = 250.0,
) -> np.ndarray:
    rec = recorded.astype(np.float64)
    inv = inverse.astype(np.float64)
    nfft = 1 << (len(rec) + len(inv) - 1).bit_length()
    ir = np.fft.irfft(np.fft.rfft(rec, nfft) * np.fft.rfft(inv, nfft), nfft)
    peak = int(np.argmax(np.abs(ir)))
    pre = int(round(pre_ms * rate / 1000.0))
    total = int(round(length_ms * rate / 1000.0))
    start = max(0, peak - pre)
    end = min(len(ir), start + total)
    trimmed = ir[start:end]
    if len(trimmed) < total:
        trimmed = np.pad(trimmed, (0, total - len(trimmed)))
    scale = float(np.max(np.abs(trimmed)))
    if scale > 0:
        trimmed = trimmed / scale * 0.9
    return trimmed.astype(np.float32)


def band_response_db(ir: np.ndarray, rate: int = RATE) -> dict[str, float]:
    nfft = max(4096, 1 << (len(ir) - 1).bit_length())
    spec = np.abs(np.fft.rfft(ir.astype(np.float64), nfft)) + 1e-12
    freqs = np.fft.rfftfreq(nfft, 1.0 / rate)
    raw = {}
    for low, high in BANDS:
        mask = (freqs >= low) & (freqs < high)
        raw[f"{low}-{high}Hz"] = 20.0 * math.log10(
            float(np.sqrt(np.mean(spec[mask] ** 2)))
        )
    ref = raw["1000-2000Hz"]
    return {k: round(v - ref, 1) for k, v in raw.items()}


def audio_stats(samples: np.ndarray) -> dict[str, float]:
    if len(samples) == 0:
        return {"seconds": 0.0, "rms_dbfs": -120.0, "p95_dbfs": -120.0, "peak": 0}
    arr = samples.astype(np.float64)
    rms = math.sqrt(float(np.mean(arr * arr))) / 32768.0
    step = RATE // 100
    n = (len(arr) // step) * step
    if n > 0:
        frames = arr[:n].reshape(-1, step)
        frame_db = 20.0 * np.log10(
            np.sqrt(np.mean(frames * frames, axis=1)) / 32768.0 + 1e-6
        )
        p95 = float(np.percentile(frame_db, 95))
    else:
        p95 = -120.0
    return {
        "seconds": round(len(samples) / RATE, 2),
        "rms_dbfs": round(20.0 * math.log10(max(rms, 1e-6)), 1),
        "p95_dbfs": round(p95, 1),
        "peak": int(np.max(np.abs(samples))),
    }


def write_wav(path: Path, samples: np.ndarray, rate: int = RATE) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if samples.dtype != np.int16:
        pcm = np.clip(samples * 32767.0, -32768, 32767).astype(np.int16)
    else:
        pcm = samples
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(pcm.astype("<i2").tobytes())


class Recorder:
    def __init__(self, port: str) -> None:
        self.link = serial.Serial()
        self.link.port = port
        self.link.baudrate = BAUD
        self.link.timeout = 0.05
        self.link.dtr = False
        self.link.rts = False
        self.link.open()
        self.parser = FrameParser()
        self.lock = threading.Lock()
        self.running = True
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    def _loop(self) -> None:
        while self.running:
            chunk = self.link.read(16384)
            if chunk:
                now = time.monotonic()
                with self.lock:
                    self.parser.feed(chunk, now)

    def send(self, keys: str) -> None:
        self.link.write(keys.encode())

    def wait_line(self, needle: str, start: float, seconds: float = 3.0) -> str | None:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            with self.lock:
                for t, line in self.parser.lines:
                    if t >= start and needle in line:
                        return line
            time.sleep(0.03)
        return None

    def set_wake(self, want: bool) -> None:
        for _ in range(3):
            start = time.monotonic()
            self.send("w")
            line = self.wait_line("slate.wake:", start, 2.0)
            if line is None:
                return
            if ("slate.wake: on" in line) == want:
                return

    def drain_audio(self) -> np.ndarray:
        with self.lock:
            raw = b"".join(self.parser.audio)
            self.parser.audio.clear()
        usable = len(raw) - (len(raw) % 2)
        if usable == 0:
            return np.zeros(0, dtype=np.int16)
        return np.frombuffer(raw[:usable], dtype="<i2").copy()

    def record_window(self, action, lead: float = 0.4, tail: float = 0.6) -> np.ndarray:
        self.send("a1")
        time.sleep(0.15)
        self.drain_audio()
        time.sleep(lead)
        action()
        time.sleep(tail)
        self.send("x0")
        time.sleep(0.15)
        return self.drain_audio()

    def close(self) -> None:
        self.running = False
        self.thread.join(timeout=1.0)
        self.link.close()


def run(port: str, output: Path) -> dict:
    output.mkdir(parents=True, exist_ok=True)
    rec = Recorder(port)
    try:
        time.sleep(0.6)
        rec.send("x0")
        time.sleep(0.3)
        rec.set_wake(False)
        time.sleep(0.2)

        print("slate.capture: recording 3 s room and PDM noise floor", flush=True)
        noise = rec.record_window(lambda: time.sleep(3.0), lead=0.1, tail=0.1)
        write_wav(output / "board_noise.wav", noise)
        noise_stats = audio_stats(noise)
        print(f"  noise: {noise_stats}", flush=True)

        print(
            "slate.capture: playing 3 s log sine sweep for room + PDM RIR", flush=True
        )
        sweep, inv = make_sweep()
        with tempfile.TemporaryDirectory(prefix="slate-sweep-") as work:
            sweep_path = Path(work) / "sweep.wav"
            write_wav(sweep_path, sweep)
            recorded_sweep = rec.record_window(
                lambda: subprocess.run(["afplay", str(sweep_path)], check=True),
                lead=0.4,
                tail=0.6,
            )
        write_wav(output / "board_sweep_raw.wav", recorded_sweep)
        rir = deconvolve_rir(recorded_sweep, inv)
        write_wav(output / "board_rir.wav", rir)
        bands = band_response_db(rir)
        print(f"  sweep: {audio_stats(recorded_sweep)} bands_db={bands}", flush=True)

        entries = []
        for i, (voice, rate) in enumerate(WAKE_CLIPS):
            samples = rec.record_window(
                lambda v=voice, r=rate: subprocess.run(
                    ["say", "-v", v, "-r", str(r), "hey slate"], check=True
                ),
                lead=0.4,
                tail=0.6,
            )
            rel = f"wake_{i:02d}.wav"
            write_wav(output / rel, samples)
            stats = audio_stats(samples)
            entries.append(
                {
                    "file": rel,
                    "kind": "wake",
                    "text": "hey slate",
                    "voice": voice,
                    "rate": rate,
                    **stats,
                }
            )
            print(
                f"  wake {i + 1}/{len(WAKE_CLIPS)} {voice} r{rate}: {stats}", flush=True
            )

        for i, (text, voice, rate) in enumerate(DECOY_CLIPS):
            samples = rec.record_window(
                lambda t=text, v=voice, r=rate: subprocess.run(
                    ["say", "-v", v, "-r", str(r), t], check=True
                ),
                lead=0.4,
                tail=0.6,
            )
            rel = f"decoy_{i:02d}.wav"
            write_wav(output / rel, samples)
            stats = audio_stats(samples)
            entries.append(
                {
                    "file": rel,
                    "kind": "decoy",
                    "text": text,
                    "voice": voice,
                    "rate": rate,
                    **stats,
                }
            )
            print(
                f"  decoy {i + 1}/{len(DECOY_CLIPS)} {text!r} {voice}: {stats}",
                flush=True,
            )

        rec.set_wake(True)
        rec.send("0")
        summary = {
            "noise": noise_stats,
            "sweep": audio_stats(recorded_sweep),
            "bands_db_rel_1_2khz": bands,
            "clips": entries,
        }
        (output / "summary.json").write_text(json.dumps(summary, indent=1) + "\n")
        return summary
    finally:
        rec.close()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Capture board PDM mic noise, RIR sweep, and spoken clips over USB."
    )
    parser.add_argument("--port", default="/dev/cu.usbmodem101")
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("/Users/sudarshan/Code/slate/.local/sprint3/board-capture"),
    )
    args = parser.parse_args()
    summary = run(args.port, args.output)
    print(
        json.dumps(
            {
                "noise": summary["noise"],
                "sweep": summary["sweep"],
                "bands_db_rel_1_2khz": summary["bands_db_rel_1_2khz"],
                "clip_count": len(summary["clips"]),
            },
            indent=1,
        )
    )


if __name__ == "__main__":
    main()
