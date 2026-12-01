import json
import os
import wave
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

os.environ["OMP_NUM_THREADS"] = "1"
os.environ["OPENBLAS_NUM_THREADS"] = "1"
os.environ["MKL_NUM_THREADS"] = "1"
os.environ["ORT_NUM_THREADS"] = "1"

import numpy as np
import onnxruntime as ort
from scipy.signal import resample_poly

OUT_ROOT = Path("/tmp/lane3-neon-76a9391d/kokoro_wavs")
MODEL_PATH = "/tmp/lane3-wake/kokoro/kokoro-v1.0.onnx"
VOICES_PATH = "/tmp/lane3-wake/kokoro/voices-v1.0.bin"

BASE_VOICES_US = [
    "af_alloy",
    "af_aoede",
    "af_bella",
    "af_heart",
    "af_kore",
    "af_nicole",
    "af_nova",
    "af_sky",
    "am_adam",
    "am_echo",
    "am_fenrir",
    "am_liam",
    "am_michael",
    "am_onyx",
    "am_puck",
    "am_santa",
]

BASE_VOICES_GB = [
    "bf_emma",
    "bf_isabella",
    "bf_lily",
    "bm_fable",
    "bm_george",
    "bm_lewis",
]

NOCOMMA_CMDS = [
    ("Hey Slate turn on the desk light.", 1.00),
    ("Hey Slate turn on the desk light.", 1.15),
    ("Hey Slate what time is it?", 1.05),
    ("Hey Slate check the weather today.", 1.05),
    ("Hey Slate set a timer for five minutes.", 1.05),
    ("Hey Slate remind me to call home.", 1.05),
    ("Hey Slate how does tomorrow look?", 1.05),
    ("Hey Slate read my latest message.", 1.05),
]

TARGETED_DECOYS = [
    ("hey state", 0.85),
    ("Hey state.", 0.95),
    ("Hey, state!", 1.05),
    ("hey state", 1.15),
    ("hey state", 1.25),
    ("hey plate", 0.85),
    ("Hey plate.", 0.95),
    ("Hey, plate!", 1.05),
    ("hey plate", 1.15),
    ("hey plate", 1.25),
    ("hey Siri", 0.85),
    ("Hey Siri.", 1.00),
    ("Hey, Siri!", 1.15),
    ("clean slate", 0.85),
    ("Clean slate.", 1.00),
    ("Clean, slate!", 1.15),
    ("hey slay", 0.85),
    ("Hey slay.", 1.00),
    ("hey sleigh", 0.85),
    ("Hey sleigh.", 1.00),
    ("hey skate", 0.95),
    ("hey late", 0.95),
    ("stay late", 0.95),
    ("hello slate", 0.95),
]

_KOKORO = None


def _init_worker():
    global _KOKORO
    from kokoro_onnx import Kokoro

    sess_opts = ort.SessionOptions()
    sess_opts.intra_op_num_threads = 1
    sess_opts.inter_op_num_threads = 1
    _KOKORO = Kokoro.from_session(
        ort.InferenceSession(MODEL_PATH, sess_options=sess_opts, providers=["CPUExecutionProvider"]),
        VOICES_PATH,
    )


def _save_16k(path: Path, samples: np.ndarray, sr: int):
    if sr != 16000:
        samples = resample_poly(samples.astype(np.float64), 2, 3)
    peak = float(np.max(np.abs(samples))) + 1e-9
    if peak > 0.95:
        samples = samples * (0.95 / peak)
    pcm = np.clip(np.round(samples * 32767.0), -32768, 32767).astype("<i2")
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(pcm.tobytes())


def _run_job(job: dict) -> int:
    name = job["name"]
    lang = job["lang"]
    done = 0
    for cat, idx, text, speed in job["items"]:
        out_path = OUT_ROOT / cat / f"{name}_{idx:03d}.wav"
        if out_path.exists():
            done += 1
            continue
        try:
            audio, sr = _KOKORO.create(text, voice=name, speed=speed, lang=lang)
            if len(audio) >= 1200:
                _save_16k(out_path, audio, sr)
                done += 1
        except Exception:
            pass
    return done


def main():
    jobs = []
    for v in BASE_VOICES_US:
        items = [("pos_cmd_nocomma", i, t, s) for i, (t, s) in enumerate(NOCOMMA_CMDS)] + [
            ("neg_targeted", i, t, s) for i, (t, s) in enumerate(TARGETED_DECOYS)
        ]
        jobs.append({"name": v, "lang": "en-us", "items": items})
    for v in BASE_VOICES_GB:
        items = [("pos_cmd_nocomma", i, t, s) for i, (t, s) in enumerate(NOCOMMA_CMDS)] + [
            ("neg_targeted", i, t, s) for i, (t, s) in enumerate(TARGETED_DECOYS)
        ]
        jobs.append({"name": v, "lang": "en-gb", "items": items})

    total = 0
    with ProcessPoolExecutor(max_workers=22, initializer=_init_worker) as pool:
        for c in pool.map(_run_job, jobs):
            total += c
    print(json.dumps({"v3_generated": total}))


if __name__ == "__main__":
    main()
