import ctypes
import math
import os
import shutil
import wave
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

os.environ["OMP_NUM_THREADS"] = "1"
os.environ["OPENBLAS_NUM_THREADS"] = "1"
os.environ["MKL_NUM_THREADS"] = "1"
os.environ["ORT_NUM_THREADS"] = "1"

import numpy as np
import onnxruntime as ort
from mmap_ninja.ragged import RaggedMmap
from scipy.signal import butter, fftconvolve, resample_poly, sosfilt

WORK = Path("/tmp/lane3-neon-76a9391d")
BOARD_DIR = Path("/workspace/slate/.local/sprint3/board-capture")
OUT_MMAP = WORK / "features_v4/neg_great_v5/training/neg_great_v5_mmap"
MODEL_PATH = "/tmp/lane3-wake/kokoro/kokoro-v1.0.onnx"
VOICES_PATH = "/tmp/lane3-wake/kokoro/voices-v1.0.bin"

VOICES = [
    ("af_alloy", "en-us"),
    ("af_aoede", "en-us"),
    ("af_bella", "en-us"),
    ("af_heart", "en-us"),
    ("af_kore", "en-us"),
    ("af_nicole", "en-us"),
    ("af_nova", "en-us"),
    ("am_adam", "en-us"),
    ("am_fenrir", "en-us"),
    ("am_liam", "en-us"),
    ("am_michael", "en-us"),
    ("am_onyx", "en-us"),
    ("am_puck", "en-us"),
    ("am_santa", "en-us"),
    ("bf_emma", "en-gb"),
    ("bf_lily", "en-gb"),
    ("bm_george", "en-gb"),
    ("bm_lewis", "en-gb"),
]

PHRASES = [
    ("hey great", 0.85),
    ("Hey great.", 0.96),
    ("Hey, great!", 1.08),
    ("hey great", 1.20),
    ("hey grate", 1.00),
    ("hey plate", 0.86),
    ("Hey plate.", 1.00),
    ("Hey, plate!", 1.14),
    ("hey state", 0.86),
    ("Hey state.", 1.00),
    ("Hey, state!", 1.14),
    ("hey slay", 0.90),
    ("hey sleigh", 0.90),
    ("clean slate", 0.95),
    ("hello slate", 0.95),
    ("hey Siri", 0.95),
]

_KOKORO = None
_LIB = None
_RIR = None
_NOISE = None


def _init():
    global _KOKORO, _LIB, _RIR, _NOISE
    from kokoro_onnx import Kokoro

    so = ort.SessionOptions()
    so.intra_op_num_threads = 1
    so.inter_op_num_threads = 1
    _KOKORO = Kokoro.from_session(
        ort.InferenceSession(MODEL_PATH, sess_options=so, providers=["CPUExecutionProvider"]),
        VOICES_PATH,
    )
    _LIB = ctypes.CDLL(str(WORK / "libmicrofe.so"))
    _LIB.extract_features_10ms.argtypes = [
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_void_p,
        ctypes.c_int,
    ]
    _LIB.extract_features_10ms.restype = ctypes.c_int
    with wave.open(str(BOARD_DIR / "board_rir.wav")) as w:
        r = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2").astype(np.float64) / 32768.0
    _RIR = r / (math.sqrt(float(np.sum(r * r))) + 1e-12)
    with wave.open(str(BOARD_DIR / "board_noise.wav")) as w:
        _NOISE = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2").astype(np.float64)


def _worker(args):
    vi, (vname, lang) = args
    rng = np.random.default_rng(55500 + vi)
    specs = []
    for txt, spd in PHRASES:
        try:
            audio, sr = _KOKORO.create(txt, voice=vname, speed=spd, lang=lang)
        except Exception:
            continue
        if len(audio) < 1200:
            continue
        s16 = resample_poly(audio.astype(np.float64), 2, 3)
        peak = float(np.max(np.abs(s16))) + 1e-9
        s16 = s16 * (0.9 * 32767.0 / peak)
        for _ in range(10):
            rate = float(rng.uniform(0.84, 1.20))
            out_len = max(160, int(round(len(s16) / rate)))
            sig = np.interp(np.linspace(0, len(s16) - 1, out_len), np.arange(len(s16)), s16)
            conv = fftconvolve(sig, _RIR)
            n = (len(conv) // 160) * 160
            if n < 320:
                continue
            fr = conv[:n].reshape(-1, 160)
            p95 = float(np.percentile(20 * np.log10(np.sqrt(np.mean(fr * fr, axis=1)) / 32768.0 + 1e-6), 95))
            sp_db = float(rng.uniform(-42.0, -24.0))
            no_db = float(rng.uniform(-52.0, -40.0))
            conv = conv * (10.0 ** ((sp_db - p95) / 20.0))
            lead = int(round(float(rng.uniform(1.75, 2.25)) * 16000))
            tot = lead + len(conv) + 8000
            rolled = np.roll(_NOISE, int(rng.integers(0, len(_NOISE))))
            bg = np.tile(rolled, tot // len(rolled) + 2)[:tot].copy()
            bg_db = 20.0 * math.log10(max(math.sqrt(float(np.mean(bg * bg))) / 32768.0, 1e-6))
            bg *= 10.0 ** ((no_db - bg_db) / 20.0)
            if rng.random() < 0.6:
                w = rng.normal(0.0, 1.0, tot)
                sos = butter(2, float(rng.uniform(2500.0, 6800.0)) / 8000.0, btype="low", output="sos")
                h = sosfilt(sos, w)
                h /= math.sqrt(float(np.mean(h * h)) + 1e-12)
                bg += h * 32768.0 * (10.0 ** ((no_db + float(rng.uniform(-8.0, 2.0))) / 20.0))
            bg[lead : lead + len(conv)] += conv
            pcm = np.ascontiguousarray(np.clip(np.round(bg), -32768, 32767), dtype=np.int16)
            max_f = len(pcm) // 160 + 4
            out = np.zeros((max_f, 40), dtype=np.uint16)
            nf = _LIB.extract_features_10ms(pcm.ctypes.data, len(pcm), out.ctypes.data, max_f)
            end_f = (lead + 160 + len(sig)) // 160
            cut = min(nf, max(244, end_f + int(rng.integers(1, 24))))
            if cut >= 244:
                specs.append(out[cut - 244 : cut].copy())
    return specs


def main():
    all_specs = []
    with ProcessPoolExecutor(max_workers=18, initializer=_init) as pool:
        for batch in pool.map(_worker, list(enumerate(VOICES))):
            all_specs.extend(batch)
    if OUT_MMAP.exists():
        shutil.rmtree(OUT_MMAP)
    OUT_MMAP.parent.mkdir(parents=True, exist_ok=True)
    RaggedMmap.from_lists(str(OUT_MMAP), all_specs)
    print(f"Wrote {len(all_specs)} targeted great/plate/state specs -> {OUT_MMAP}")


if __name__ == "__main__":
    main()
