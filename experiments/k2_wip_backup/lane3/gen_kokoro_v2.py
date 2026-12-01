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

EXTRA_ACCENT_VOICES = [
    ("hf_alpha", "en-gb"),
    ("hf_beta", "en-gb"),
    ("hm_omega", "en-gb"),
    ("hm_psi", "en-us"),
    ("ff_siwis", "en-gb"),
    ("ef_dora", "en-us"),
    ("em_alex", "en-us"),
    ("pf_dora", "en-us"),
    ("pm_alex", "en-us"),
    ("jf_alpha", "en-us"),
    ("zf_xiaobei", "en-us"),
]

EXTRA_BLENDS = [
    ("blend_18", "af_bella", "af_aoede", 0.5, "en-us"),
    ("blend_19", "af_nicole", "af_heart", 0.6, "en-us"),
    ("blend_20", "af_kore", "bf_emma", 0.5, "en-gb"),
    ("blend_21", "af_alloy", "bf_lily", 0.5, "en-us"),
    ("blend_22", "af_nova", "hf_alpha", 0.6, "en-gb"),
    ("blend_23", "am_adam", "hm_omega", 0.6, "en-gb"),
    ("blend_24", "am_liam", "am_puck", 0.5, "en-us"),
    ("blend_25", "bf_emma", "ff_siwis", 0.5, "en-gb"),
    ("blend_26", "af_heart", "ef_dora", 0.6, "en-us"),
    ("blend_27", "bm_george", "bm_lewis", 0.5, "en-gb"),
]

POS_SPECS_EXTRA = [
    ("Hey Slate.", 0.76),
    ("Hey Slate.", 0.88),
    ("Hey Slate.", 1.00),
    ("Hey Slate.", 1.12),
    ("Hey Slate.", 1.24),
    ("Hey, Slate.", 0.86),
    ("Hey, Slate.", 1.00),
    ("Hey, Slate.", 1.16),
    ("Hey Slate!", 0.92),
    ("Hey Slate!", 1.10),
    ("Hey, Slate?", 0.95),
    ("Hey... Slate.", 0.95),
    ("hey slate", 0.85),
    ("hey slate", 1.00),
    ("hey slate", 1.18),
]

CMD_SENTENCES = [
    ("Hey Slate, what time is it?", 0.95),
    ("Hey Slate, turn on the desk light.", 0.95),
    ("Hey Slate, turn on the desk light.", 1.12),
    ("Hey Slate, check the weather today.", 1.00),
    ("Hey Slate, set a timer for five minutes.", 1.00),
    ("Hey Slate, how does tomorrow look?", 1.00),
    ("Hey Slate, remind me to call home.", 0.98),
    ("Hey Slate, read my latest message.", 1.00),
    ("Hey Slate, what is on my calendar?", 1.00),
    ("Hey Slate, stop the music.", 1.05),
    ("Hey Slate, tell me the news.", 1.08),
    ("Hey Slate, good morning.", 0.90),
]

EXTRA_HARD_DECOYS = [
    ("hey plate", 0.84),
    ("Hey plate.", 0.95),
    ("Hey, plate!", 1.08),
    ("hey plate", 1.18),
    ("hey plates", 1.00),
    ("clean slate", 0.84),
    ("Clean slate.", 0.95),
    ("Clean, slate!", 1.08),
    ("clean slate", 1.18),
    ("a clean slate", 1.00),
    ("blank slate", 0.92),
    ("hello slate", 0.92),
    ("Hello slate.", 1.08),
    ("stay late", 0.92),
    ("Stay late.", 1.08),
    ("hey great", 0.92),
    ("hey slay", 0.84),
    ("hey sleigh", 0.84),
    ("hey slay", 1.16),
    ("hey sleigh", 1.16),
    ("hey state", 0.88),
    ("hey skate", 0.88),
    ("hey late", 0.86),
    ("hey Siri", 0.90),
    ("hey flake", 1.00),
    ("hey glaze", 1.00),
    ("hey blaze", 1.00),
    ("hey flame", 1.00),
    ("hey plane", 1.00),
    ("hey place", 1.00),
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
    blend = job.get("blend")
    if blend is not None:
        v1 = _KOKORO.get_voice_style(blend[0])
        v2 = _KOKORO.get_voice_style(blend[1])
        voice_arg = blend[2] * v1 + (1.0 - blend[2]) * v2
    else:
        voice_arg = name
    done = 0
    for cat, idx, text, speed in job["items"]:
        out_path = OUT_ROOT / cat / f"{name}_{idx:03d}.wav"
        if out_path.exists():
            done += 1
            continue
        try:
            audio, sr = _KOKORO.create(text, voice=voice_arg, speed=speed, lang=lang)
            if len(audio) >= 1200:
                _save_16k(out_path, audio, sr)
                done += 1
        except Exception:
            pass
    return done


def main():
    jobs = []
    all_base = [(v, "en-us", None) for v in BASE_VOICES_US] + [
        (v, "en-gb", None) for v in BASE_VOICES_GB
    ]
    for v, lang, b in all_base:
        items = []
        for idx, (txt, spd) in enumerate(CMD_SENTENCES):
            items.append(("pos_cmd_real", idx, txt, spd))
        for idx, (txt, spd) in enumerate(EXTRA_HARD_DECOYS):
            items.append(("neg_extra_hard", idx, txt, spd))
        jobs.append({"name": v, "lang": lang, "blend": b, "items": items})

    for v, lang in EXTRA_ACCENT_VOICES:
        items = []
        for idx, (txt, spd) in enumerate(POS_SPECS_EXTRA):
            items.append(("pos", 100 + idx, txt, spd))
        for idx, (txt, spd) in enumerate(CMD_SENTENCES[:8]):
            items.append(("pos_cmd_real", idx, txt, spd))
        for idx, (txt, spd) in enumerate(EXTRA_HARD_DECOYS[:16]):
            items.append(("neg_extra_hard", idx, txt, spd))
        jobs.append({"name": v, "lang": lang, "blend": None, "items": items})

    for bname, v1, v2, alpha, lang in EXTRA_BLENDS:
        items = []
        for idx, (txt, spd) in enumerate(POS_SPECS_EXTRA):
            items.append(("pos", 100 + idx, txt, spd))
        for idx, (txt, spd) in enumerate(CMD_SENTENCES[:8]):
            items.append(("pos_cmd_real", idx, txt, spd))
        for idx, (txt, spd) in enumerate(EXTRA_HARD_DECOYS[:16]):
            items.append(("neg_extra_hard", idx, txt, spd))
        jobs.append({"name": bname, "lang": lang, "blend": (v1, v2, alpha), "items": items})

    total = 0
    with ProcessPoolExecutor(max_workers=28, initializer=_init_worker) as pool:
        for c in pool.map(_run_job, jobs):
            total += c
    print(json.dumps({"extra_generated": total}))


if __name__ == "__main__":
    main()
