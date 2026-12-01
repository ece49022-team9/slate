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

BLENDS = [
    ("blend_00", "af_bella", "bf_emma", 0.5, "en-us"),
    ("blend_01", "af_nova", "bf_lily", 0.5, "en-gb"),
    ("blend_02", "af_heart", "af_kore", 0.6, "en-us"),
    ("blend_03", "af_alloy", "af_nicole", 0.5, "en-us"),
    ("blend_04", "af_aoede", "bf_emma", 0.4, "en-gb"),
    ("blend_05", "am_adam", "bm_george", 0.5, "en-us"),
    ("blend_06", "am_liam", "bm_lewis", 0.5, "en-gb"),
    ("blend_07", "am_michael", "am_puck", 0.5, "en-us"),
    ("blend_08", "am_fenrir", "am_onyx", 0.5, "en-us"),
    ("blend_09", "am_puck", "bm_george", 0.4, "en-gb"),
    ("blend_10", "af_bella", "am_liam", 0.7, "en-us"),
    ("blend_11", "bf_lily", "bm_lewis", 0.7, "en-gb"),
    ("blend_12", "af_kore", "af_nova", 0.5, "en-us"),
    ("blend_13", "am_santa", "bm_george", 0.5, "en-gb"),
    ("blend_14", "af_nicole", "bf_lily", 0.5, "en-us"),
    ("blend_15", "am_onyx", "am_adam", 0.6, "en-us"),
    ("blend_16", "af_aoede", "af_heart", 0.5, "en-us"),
    ("blend_17", "bm_lewis", "am_michael", 0.6, "en-gb"),
]

VAL_VOICES = {"af_sky", "am_echo", "bf_isabella", "bm_fable"}

POS_SPECS = [
    ("Hey Slate.", 0.80),
    ("Hey Slate.", 0.88),
    ("Hey Slate.", 0.94),
    ("Hey Slate.", 1.00),
    ("Hey Slate.", 1.08),
    ("Hey Slate.", 1.16),
    ("Hey Slate.", 1.25),
    ("Hey, Slate.", 0.84),
    ("Hey, Slate.", 0.96),
    ("Hey, Slate.", 1.04),
    ("Hey, Slate.", 1.14),
    ("Hey, Slate.", 1.22),
    ("Hey Slate!", 0.86),
    ("Hey Slate!", 0.98),
    ("Hey Slate!", 1.10),
    ("Hey Slate!", 1.20),
    ("Hey, Slate?", 0.88),
    ("Hey, Slate?", 1.00),
    ("Hey, Slate?", 1.12),
    ("Hey... Slate.", 0.85),
    ("Hey... Slate.", 1.00),
    ("Hey... Slate.", 1.15),
    ("Hey, Slate,", 0.90),
    ("Hey, Slate,", 1.02),
    ("Hey, Slate,", 1.16),
    ("hey slate", 0.82),
    ("hey slate", 0.92),
    ("hey slate", 1.00),
    ("hey slate", 1.10),
    ("hey slate", 1.22),
]

NEG_NO_T = [
    ("hey slay", 0.90),
    ("Hey slay.", 1.00),
    ("Hey, slay!", 1.10),
    ("hey sleigh", 0.90),
    ("Hey sleigh.", 1.00),
    ("Hey, sleigh!", 1.10),
    ("hey slays", 1.00),
    ("hey slayed", 1.00),
    ("hey slave", 1.00),
    ("hey slade", 1.00),
    ("hey slain", 1.00),
    ("hey splay", 1.00),
    ("hey say", 1.00),
    ("hey stay", 1.00),
    ("hey spray", 1.00),
    ("hey sway", 1.00),
    ("hey stray", 1.00),
    ("hey play", 1.00),
    ("hey clay", 1.00),
    ("hey gray", 1.00),
]

NEG_ONSET = [
    ("hey late", 0.92),
    ("Hey late.", 1.05),
    ("hey plate", 0.95),
    ("Hey plate.", 1.08),
    ("hey state", 0.95),
    ("Hey state.", 1.08),
    ("hey skate", 0.95),
    ("hey Kate", 1.00),
    ("hey Nate", 1.00),
    ("hey great", 1.00),
    ("hey eight", 1.00),
    ("hey gate", 1.00),
    ("hey mate", 1.00),
    ("hey wait", 1.00),
    ("hey date", 1.00),
    ("hey straight", 1.00),
    ("hey blade", 1.00),
    ("hey shade", 1.00),
]

NEG_PREFIX = [
    ("slate", 0.95),
    ("Slate.", 1.08),
    ("clean slate", 0.92),
    ("Clean slate.", 1.05),
    ("blank slate", 1.00),
    ("hello slate", 0.95),
    ("Hello, slate.", 1.08),
    ("hi slate", 1.00),
    ("okay slate", 1.00),
    ("my slate", 1.00),
    ("the slate", 1.00),
    ("new slate", 1.00),
    ("gray slate", 1.00),
    ("play slate", 1.00),
    ("say slate", 1.00),
    ("stay late", 1.00),
]

NEG_CONF = [
    ("hey Siri", 0.95),
    ("Hey Siri.", 1.08),
    ("hey Google", 1.00),
    ("Alexa", 1.00),
    ("hey there", 1.00),
    ("hey set", 1.00),
    ("hey sleep", 1.00),
    ("hey slip", 1.00),
    ("hey slow", 1.00),
    ("hey slide", 1.00),
    ("hey slice", 1.00),
    ("hey slight", 1.00),
    ("hey slot", 1.00),
    ("hey later", 1.00),
    ("today's date", 1.00),
    ("what's the date", 1.00),
]

PREFIX_WORDS = [
    "clean",
    "blank",
    "hello",
    "hi",
    "okay",
    "stay",
    "play",
    "say",
    "gray",
    "new",
    "fresh",
    "stone",
]

CMD_TAILS = [
    "what time is it?",
    "check the weather today.",
    "set a timer for five minutes.",
    "what is on my calendar?",
    "remind me to call home.",
    "turn on the desk light.",
    "read my latest message.",
    "how does tomorrow look?",
    "stop the timer.",
    "play some music.",
]

TALK_SENTENCES = [
    "We started with a clean slate after moving to the new office.",
    "Hey there, can you check today's date before the meeting starts?",
    "The roof tiles were made of dark gray slate from the quarry.",
    "Wait until eight o'clock because traffic is running late tonight.",
    "Please pass the clean plate and put the glass on the table.",
    "She stayed late at the studio working on the final design.",
    "The morning breeze felt cool and clear along the western bridge.",
    "Let me know when the package arrives at the front desk.",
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


def _run_voice_job(job: dict) -> int:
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
    OUT_ROOT.mkdir(parents=True, exist_ok=True)
    voices = []
    for v in BASE_VOICES_US:
        voices.append({"name": v, "lang": "en-us", "blend": None})
    for v in BASE_VOICES_GB:
        voices.append({"name": v, "lang": "en-gb", "blend": None})
    for bname, v1, v2, alpha, lang in BLENDS:
        voices.append({"name": bname, "lang": lang, "blend": (v1, v2, alpha)})

    jobs = []
    for vi, v in enumerate(voices):
        items = []
        for idx, (txt, spd) in enumerate(POS_SPECS):
            items.append(("pos", idx, txt, spd))
        for idx, (txt, spd) in enumerate(NEG_NO_T):
            items.append(("neg_no_t", idx, txt, spd))
        for idx, (txt, spd) in enumerate(NEG_ONSET):
            items.append(("neg_onset", idx, txt, spd))
        for idx, (txt, spd) in enumerate(NEG_PREFIX):
            items.append(("neg_prefix", idx, txt, spd))
        for idx, (txt, spd) in enumerate(NEG_CONF):
            items.append(("neg_conf", idx, txt, spd))
        if vi < 18:
            for idx, txt in enumerate(PREFIX_WORDS):
                items.append(("prefix_words", idx, txt, 1.0))
            for idx, txt in enumerate(CMD_TAILS):
                items.append(("cmd_tails", idx, txt, 1.0))
        if vi < 22:
            for idx, txt in enumerate(TALK_SENTENCES):
                items.append(("talk", idx, txt, 1.0))
        jobs.append({**v, "items": items})

    total = 0
    with ProcessPoolExecutor(max_workers=28, initializer=_init_worker) as pool:
        for count in pool.map(_run_voice_job, jobs):
            total += count

    meta = {
        "total_clips": total,
        "voices": [v["name"] for v in voices],
        "val_voices": sorted(VAL_VOICES),
    }
    (OUT_ROOT / "meta.json").write_text(json.dumps(meta, indent=2) + "\n")
    print(json.dumps(meta))


if __name__ == "__main__":
    main()
