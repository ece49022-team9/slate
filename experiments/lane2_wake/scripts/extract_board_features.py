import ctypes
import json
import math
import os
import sys
import time
import wave
from multiprocessing import Pool
from pathlib import Path

import numpy as np
import soundfile as sf
from mmap_ninja.ragged import RaggedMmap

ROOT = Path("/home/blob/wake")
SLATE = Path("/workspace/slate")
BOARD_CAPTURE = SLATE / ".local/sprint3/board-capture"
BLOB_CLIPS = SLATE / ".local/sprint3/train-blob-clips"
VOICES_JSON = SLATE / "firmware/wake/voices.json"

OUT_20 = ROOT / "features_lane2_20ms"
OUT_10 = ROOT / "features_lane2_10ms"

_LIB = None
_RIR_POOL = None
_BOARD_NOISE = None
_AUDIOSET_PATHS = None
_CONT_PATHS = None


def read_wav_s16(path: Path) -> np.ndarray:
    arr, sr = sf.read(str(path), dtype="float64", always_2d=False)
    if arr.ndim > 1:
        arr = arr.mean(axis=1)
    if sr != 16000 and len(arr) > 0:
        out_len = max(1, int(round(len(arr) * 16000.0 / sr)))
        xs = np.linspace(0.0, len(arr) - 1, out_len, dtype=np.float64)
        arr = np.interp(xs, np.arange(len(arr)), arr)
    return np.clip(np.round(arr * 32768.0), -32768, 32767).astype(np.int16)


def p95_hop_dbfs(arr: np.ndarray) -> float:
    n = (len(arr) // 160) * 160
    if n == 0:
        return -120.0
    frames = arr[:n].reshape(-1, 160)
    db = 20.0 * np.log10(np.sqrt(np.mean(frames * frames, axis=1)) / 32768.0 + 1e-6)
    return float(np.percentile(db, 95))


def trim_speech(pcm: np.ndarray, pad_samples: int = 640) -> np.ndarray:
    if len(pcm) <= pad_samples * 2:
        return pcm
    peak = float(np.max(np.abs(pcm)))
    if peak < 16.0:
        return pcm
    idx = np.where(np.abs(pcm) > peak * 0.015)[0]
    if len(idx) == 0:
        return pcm
    s = max(0, int(idx[0]) - pad_samples)
    e = min(len(pcm), int(idx[-1]) + 1 + pad_samples)
    return pcm[s:e]


def stretch_f64(arr: np.ndarray, rate: float) -> np.ndarray:
    if abs(rate - 1.0) < 1e-3 or len(arr) < 32:
        return arr
    out_len = max(160, int(round(len(arr) / rate)))
    xs = np.linspace(0.0, len(arr) - 1, out_len, dtype=np.float64)
    return np.interp(xs, np.arange(len(arr)), arr)


def build_rir_pool(seed: int = 20261201) -> list[np.ndarray]:
    rng = np.random.default_rng(seed)
    board_rir = read_wav_s16(BOARD_CAPTURE / "board_rir.wav").astype(np.float64) / 32768.0
    board_rir = board_rir / (math.sqrt(float(np.sum(board_rir * board_rir))) + 1e-12)
    pool = [board_rir]

    nfft = 1 << (len(board_rir) - 1).bit_length()
    freqs = np.fft.rfftfreq(nfft, 1.0 / 16000.0)
    spec = np.fft.rfft(board_rir, nfft)

    for _ in range(35):
        hf_extra_db = rng.uniform(-3.0, 2.5)
        hf_mask = np.clip((freqs - 3500.0) / 4000.0, 0.0, 1.0)
        lf_tilt_db = rng.uniform(-3.5, 3.5)
        lf_mask = np.clip((1500.0 - freqs) / 1500.0, 0.0, 1.0)
        bump_f = rng.uniform(250.0, 5000.0)
        bump_db = rng.uniform(-3.5, 3.5)
        bump = bump_db * np.exp(-0.5 * ((np.log2(np.maximum(freqs, 60.0) / bump_f)) / 0.55) ** 2)
        gain_curve = 10.0 ** ((hf_extra_db * hf_mask + lf_tilt_db * lf_mask + bump) / 20.0)
        v = np.fft.irfft(spec * gain_curve, nfft)[: len(board_rir)]
        rt_scale = rng.uniform(0.55, 1.8)
        decay = np.exp(-np.arange(len(v)) / (rt_scale * len(v)))
        v = v * decay
        v = v / (math.sqrt(float(np.sum(v * v))) + 1e-12)
        pool.append(v)

    mit_paths = sorted((ROOT / "mit_rirs").glob("*.wav"))
    if mit_paths:
        chosen = rng.choice(mit_paths, size=min(24, len(mit_paths)), replace=False)
        for p in chosen:
            mr = read_wav_s16(Path(p)).astype(np.float64) / 32768.0
            mr = mr[:4800]
            mr = mr / (math.sqrt(float(np.sum(mr * mr))) + 1e-12)
            comb = np.convolve(mr, board_rir)[:6400]
            comb = comb / (math.sqrt(float(np.sum(comb * comb))) + 1e-12)
            pool.append(comb)

    return pool


def perturb_noise(noise: np.ndarray, rng: np.random.Generator) -> np.ndarray:
    if rng.random() > 0.35:
        return noise
    nfft = 1 << (len(noise) - 1).bit_length()
    freqs = np.fft.rfftfreq(nfft, 1.0 / 16000.0)
    spec = np.fft.rfft(noise, nfft)
    tilt_db = rng.uniform(-3.0, 3.0)
    tilt = 10.0 ** ((tilt_db * (freqs / 7500.0)) / 20.0)
    out = np.fft.irfft(spec * tilt, nfft)[: len(noise)]
    return out


def init_worker(rir_pool, board_noise, audioset_paths, cont_paths):
    global _LIB, _RIR_POOL, _BOARD_NOISE, _AUDIOSET_PATHS, _CONT_PATHS
    lib = ctypes.CDLL(str(ROOT / "scripts/libesp_frontend.so"))
    lib.extract_esp_features.argtypes = [
        ctypes.POINTER(ctypes.c_int16),
        ctypes.c_int,
        ctypes.c_int,
        ctypes.POINTER(ctypes.c_uint16),
        ctypes.c_int,
    ]
    lib.extract_esp_features.restype = ctypes.c_int
    _LIB = lib
    _RIR_POOL = rir_pool
    _BOARD_NOISE = board_noise
    _AUDIOSET_PATHS = audioset_paths
    _CONT_PATHS = cont_paths


def run_frontend(pcm: np.ndarray, step_ms: int) -> np.ndarray:
    hop = step_ms * 16
    max_f = len(pcm) // hop + 2
    out = np.empty((max_f, 40), dtype=np.uint16)
    n = _LIB.extract_esp_features(
        pcm.ctypes.data_as(ctypes.POINTER(ctypes.c_int16)),
        len(pcm),
        step_ms,
        out.ctypes.data_as(ctypes.POINTER(ctypes.c_uint16)),
        max_f,
    )
    return out[: max(0, n)].copy()


def build_background(total: int, rng: np.random.Generator, allow_audioset: bool = True) -> tuple[np.ndarray, float]:
    offset = int(rng.integers(0, max(1, len(_BOARD_NOISE))))
    rolled = np.roll(_BOARD_NOISE, offset).astype(np.float64)
    rolled = perturb_noise(rolled, rng)
    repeats = (total // len(rolled)) + 2
    bg = np.tile(rolled, repeats)[:total]

    u = rng.random()
    if u < 0.72:
        noise_db = float(rng.uniform(-52.5, -42.5))
    elif u < 0.88:
        noise_db = float(rng.uniform(-42.5, -38.0))
    else:
        noise_db = float(rng.uniform(-62.0, -52.5))

    bg_rms = math.sqrt(float(np.mean(bg * bg)) + 1e-12) / 32768.0
    bg *= 10.0 ** ((noise_db - 20.0 * math.log10(max(bg_rms, 1e-6))) / 20.0)

    if allow_audioset and _AUDIOSET_PATHS and rng.random() < 0.45:
        ap = _AUDIOSET_PATHS[int(rng.integers(0, len(_AUDIOSET_PATHS)))]
        try:
            a_pcm = read_wav_s16(ap).astype(np.float64)
            if len(a_pcm) >= 1600:
                if len(a_pcm) < total:
                    a_pcm = np.tile(a_pcm, (total // len(a_pcm)) + 2)[:total]
                else:
                    st = int(rng.integers(0, len(a_pcm) - total + 1))
                    a_pcm = a_pcm[st : st + total]
                if rng.random() < 0.5:
                    a_pcm = np.convolve(a_pcm, _RIR_POOL[0])[:total]
                a_rms = math.sqrt(float(np.mean(a_pcm * a_pcm)) + 1e-12) / 32768.0
                if a_rms > 1e-5:
                    amb_db = float(rng.uniform(-53.0, -37.5))
                    a_pcm *= 10.0 ** ((amb_db - 20.0 * math.log10(a_rms)) / 20.0)
                    bg += a_pcm
        except Exception:
            pass

    eff_rms = math.sqrt(float(np.mean(bg * bg)) + 1e-12) / 32768.0
    eff_db = 20.0 * math.log10(max(eff_rms, 1e-6))
    return bg, eff_db


def augment_speech_clip(
    clean_pcm: np.ndarray,
    rng: np.random.Generator,
    is_pos: bool,
    add_continuation: bool,
) -> np.ndarray:
    trimmed = trim_speech(clean_pcm, pad_samples=640).astype(np.float64)
    if rng.random() < 0.55:
        rate = float(rng.uniform(0.84, 1.18))
        trimmed = stretch_f64(trimmed, rate)

    rir_idx = 0 if rng.random() < 0.14 else int(rng.integers(0, len(_RIR_POOL)))
    rir = _RIR_POOL[rir_idx]
    conv = np.convolve(trimmed, rir)

    if rng.random() < 0.15:
        drive = float(rng.uniform(0.6, 2.0))
        peak = float(np.max(np.abs(conv))) + 1e-6
        conv = np.tanh((conv / peak) * drive) * (peak / math.tanh(drive))

    cur_p95 = p95_hop_dbfs(conv)
    u = rng.random()
    if u < 0.72:
        target_p95 = float(rng.uniform(-41.5, -22.0))
    elif u < 0.88:
        target_p95 = float(rng.uniform(-44.5, -40.0))
    else:
        target_p95 = float(rng.uniform(-22.0, -15.0))

    gain = 10.0 ** ((target_p95 - cur_p95) / 20.0) if cur_p95 > -90.0 else 1.0
    speech = conv * gain

    speech_s = len(speech) / 16000.0
    tail_s = float(rng.uniform(0.24, 0.36)) if is_pos else float(rng.uniform(0.16, 0.45))
    min_lead_s = max(1.25, 2.85 - speech_s - tail_s)
    lead_s = float(rng.uniform(min_lead_s, min_lead_s + 0.55))
    lead = int(round(lead_s * 16000))
    tail = int(round(tail_s * 16000))
    total = lead + len(speech) + tail

    bg, bg_db = build_background(total, rng, allow_audioset=True)
    if is_pos and target_p95 - bg_db < 3.5:
        boost = (bg_db + float(rng.uniform(3.5, 9.0))) - target_p95
        speech *= 10.0 ** (boost / 20.0)
        target_p95 += boost

    bg[lead : lead + len(speech)] += speech

    if is_pos and add_continuation and _CONT_PATHS and rng.random() < 0.22:
        cp = _CONT_PATHS[int(rng.integers(0, len(_CONT_PATHS)))]
        try:
            c_pcm = trim_speech(read_wav_s16(cp), pad_samples=160).astype(np.float64)
            if len(c_pcm) >= 1600:
                c_conv = np.convolve(c_pcm, rir)
                c_p95 = p95_hop_dbfs(c_conv)
                if c_p95 > -90.0:
                    c_target = target_p95 + float(rng.uniform(-4.0, 2.0))
                    c_conv *= 10.0 ** ((c_target - c_p95) / 20.0)
                    gap = int(rng.uniform(0.01, 0.10) * 16000)
                    start = lead + len(speech) + gap
                    if start < total:
                        n_copy = min(len(c_conv), total - start)
                        bg[start : start + n_copy] += c_conv[:n_copy]
        except Exception:
            pass

    return np.clip(bg, -32768, 32767).astype(np.int16)


def worker_clip_task(task):
    path_str, repeats, is_pos, slide20, slide10, seed = task
    rng = np.random.default_rng(seed)
    clean = read_wav_s16(Path(path_str))
    out20 = []
    out10 = []
    for _ in range(repeats):
        pcm = augment_speech_clip(clean, rng, is_pos=is_pos, add_continuation=is_pos)
        f20 = run_frontend(pcm, 20)
        f10 = run_frontend(pcm, 10)
        keep20 = min(len(f20), 115)
        keep10 = min(len(f10), 290)
        f20_tail = f20[-keep20:]
        f10_tail = f10[-keep10:]

        for s in range(slide20):
            end = len(f20_tail) - s
            if end >= 70:
                out20.append(f20_tail[:end])
        for s in range(slide10):
            end = len(f10_tail) - s
            if end >= 200:
                out10.append(f10_tail[:end])
    return out20, out10


def worker_bg_task(task):
    count, seed = task
    rng = np.random.default_rng(seed)
    out20 = []
    out10 = []
    for i in range(count):
        total = int(rng.uniform(3.8, 4.8) * 16000)
        bg, _ = build_background(total, rng, allow_audioset=(i % 5 != 0))
        if _CONT_PATHS and rng.random() < 0.45:
            pos = int(rng.uniform(0.8, 1.5) * 16000)
            rir = _RIR_POOL[int(rng.integers(0, len(_RIR_POOL)))]
            while pos < total - 3200:
                cp = _CONT_PATHS[int(rng.integers(0, len(_CONT_PATHS)))]
                try:
                    c_pcm = trim_speech(read_wav_s16(cp), pad_samples=160).astype(np.float64)
                    c_conv = np.convolve(c_pcm, rir)
                    c_p95 = p95_hop_dbfs(c_conv)
                    if c_p95 > -90.0:
                        c_target = float(rng.uniform(-42.0, -18.0))
                        c_conv *= 10.0 ** ((c_target - c_p95) / 20.0)
                        n_copy = min(len(c_conv), total - pos)
                        bg[pos : pos + n_copy] += c_conv[:n_copy]
                        pos += n_copy + int(rng.uniform(0.05, 0.45) * 16000)
                    else:
                        break
                except Exception:
                    break
        pcm = np.clip(bg, -32768, 32767).astype(np.int16)
        f20 = run_frontend(pcm, 20)
        f10 = run_frontend(pcm, 10)
        if len(f20) > 45:
            out20.append(f20[40:])
        if len(f10) > 90:
            out10.append(f10[80:])
    return out20, out10


def verify_speaker_split():
    voices = json.loads(VOICES_JSON.read_text())
    held_out = {v["name"].lower() for v in voices["held_out_voices"]}
    train_names = {v["name"].lower() for v in voices["train_voices"]}
    assert held_out.isdisjoint(train_names)
    for sub in ("pos", "neg"):
        for p in (BLOB_CLIPS / sub).glob("*.wav"):
            spk = p.stem.split("_")[0].lower()
            assert spk not in held_out, f"LEAK: {p} in held_out"
            assert spk in train_names, f"UNKNOWN speaker: {p}"
    print(f"Speaker split verified: {len(train_names)} train voices, 0 overlap with {len(held_out)} held_out voices.")


def write_mmaps(name: str, train20, val20, train10, val10):
    for base, tr, va in ((OUT_20, train20, val20), (OUT_10, train10, val10)):
        for folder, items in (("training", tr), ("validation", va)):
            d = base / name / folder / "wakeword_mmap"
            d.parent.mkdir(parents=True, exist_ok=True)
            if items:
                RaggedMmap.from_lists(str(d), items)
        (base / name / "done").write_text("ok")


def extract_dataset(pool, name: str, wav_paths: list[Path], repeats: int, is_pos: bool, slide20: int, slide10: int, seed_base: int, val_split_by_clip: bool):
    if (OUT_20 / name / "done").exists() and (OUT_10 / name / "done").exists():
        print(f"Skipping already done: {name}", flush=True)
        return
    t0 = time.time()
    rng = np.random.default_rng(seed_base)
    paths = list(wav_paths)
    rng.shuffle(paths)

    tasks = []
    for i, p in enumerate(paths):
        tasks.append((str(p), repeats, is_pos, slide20, slide10, seed_base + i * 97 + 1))

    train20, val20, train10, val10 = [], [], [], []
    val_cutoff = max(1, int(len(tasks) * 0.05))
    for idx, (o20, o10) in enumerate(pool.imap(worker_clip_task, tasks, chunksize=8)):
        if val_split_by_clip:
            if idx < val_cutoff:
                val20.extend(o20)
                val10.extend(o10)
            else:
                train20.extend(o20)
                train10.extend(o10)
        else:
            split20 = max(1, len(o20) // 20)
            split10 = max(1, len(o10) // 20)
            val20.extend(o20[:split20])
            train20.extend(o20[split20:])
            val10.extend(o10[:split10])
            train10.extend(o10[split10:])

    write_mmaps(name, train20, val20, train10, val10)
    print(
        f"Done {name:16s}: wavs={len(paths):5d} rep={repeats:2d} "
        f"20ms(tr={len(train20):6d}, va={len(val20):5d}) "
        f"10ms(tr={len(train10):6d}, va={len(val10):5d}) in {time.time() - t0:.1f}s",
        flush=True,
    )


def extract_bg_dataset(pool, name: str, total_clips: int, seed_base: int):
    if (OUT_20 / name / "done").exists() and (OUT_10 / name / "done").exists():
        print(f"Skipping already done: {name}", flush=True)
        return
    t0 = time.time()
    chunks = 64
    per_chunk = total_clips // chunks
    tasks = [(per_chunk, seed_base + i * 131) for i in range(chunks)]
    all20, all10 = [], []
    for o20, o10 in pool.imap(worker_bg_task, tasks):
        all20.extend(o20)
        all10.extend(o10)
    v20 = max(1, len(all20) // 20)
    v10 = max(1, len(all10) // 20)
    write_mmaps(name, all20[v20:], all20[:v20], all10[v10:], all10[:v10])
    print(
        f"Done {name:16s}: 20ms(tr={len(all20)-v20:6d}, va={v20:4d}) "
        f"10ms(tr={len(all10)-v10:6d}, va={v10:4d}) in {time.time() - t0:.1f}s",
        flush=True,
    )


def main():
    verify_speaker_split()
    rir_pool = build_rir_pool(20261201)
    board_noise = read_wav_s16(BOARD_CAPTURE / "board_noise.wav")
    audioset_paths = sorted((ROOT / "audioset_16k").glob("*.wav"))
    blob_neg = sorted((BLOB_CLIPS / "neg").glob("*.wav"))
    diverse_neg = sorted((ROOT / "samples/diverse_neg").rglob("*.wav"))
    cont_paths = blob_neg + diverse_neg[:2000]

    print(
        f"Channel pool ready: {len(rir_pool)} RIRs, board_noise={len(board_noise)} samples, "
        f"audioset_train={len(audioset_paths)}, cont_pool={len(cont_paths)}",
        flush=True,
    )

    rng = np.random.default_rng(20261201)
    piper_pos = sorted((ROOT / "samples/piper_pos").rglob("*.wav"))
    rng.shuffle(piper_pos)
    piper_pos = piper_pos[:18000]

    piper_neg = sorted((ROOT / "samples/piper_neg").rglob("*.wav"))
    rng.shuffle(piper_neg)
    piper_neg = piper_neg[:18000]

    datasets_spec = [
        ("blob_pos", sorted((BLOB_CLIPS / "pos").glob("*.wav")), 80, True, 4, 8, 100001, False),
        ("blob_neg", blob_neg, 50, False, 3, 6, 200001, False),
        ("diverse_pos", sorted((ROOT / "samples/diverse_pos").rglob("*.wav")), 3, True, 3, 6, 300001, True),
        ("diverse_neg", diverse_neg, 3, False, 2, 4, 400001, True),
        ("kokoro_pos", sorted((ROOT / "samples/kokoro_train_pos").rglob("*.wav")), 5, True, 3, 6, 500001, True),
        ("kokoro_neg", sorted((ROOT / "samples/kokoro_train_neg").rglob("*.wav")), 4, False, 2, 4, 600001, True),
        ("piper_pos", piper_pos, 1, True, 3, 5, 700001, True),
        ("piper_neg", piper_neg, 1, False, 2, 4, 800001, True),
        ("espeak_pos", sorted((ROOT / "samples/espeak_pos").rglob("*.wav")), 2, True, 2, 4, 900001, True),
        ("espeak_neg", sorted((ROOT / "samples/espeak_neg").rglob("*.wav")), 2, False, 2, 4, 1000001, True),
    ]

    workers = min(32, os.cpu_count() or 16)
    with Pool(
        processes=workers,
        initializer=init_worker,
        initargs=(rir_pool, board_noise, audioset_paths, cont_paths),
    ) as pool:
        for spec in datasets_spec:
            extract_dataset(pool, *spec)
        extract_bg_dataset(pool, "board_bg_neg", 12800, 1100001)

    print("ALL_BOARD_FEATURES_DONE", flush=True)


if __name__ == "__main__":
    main()
