import ctypes
import math
import os
import time
from multiprocessing import Pool
from pathlib import Path

import numpy as np
import soundfile as sf
from mmap_ninja.ragged import RaggedMmap

ROOT = Path("/home/blob/wake")
SLATE = Path("/workspace/slate")
BOARD_CAPTURE = SLATE / ".local/sprint3/board-capture"
BLOB_CLIPS = SLATE / ".local/sprint3/train-blob-clips"
OUT_10 = ROOT / "features_lane2_10ms"

_LIB = None
_RIR_POOL = None
_BOARD_NOISE = None
_AUDIOSET_PATHS = None
_SPEECH_POOL = None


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


def mild_tilt(arr: np.ndarray, rng: np.random.Generator) -> np.ndarray:
    if len(arr) < 256 or rng.random() > 0.5:
        return arr
    nfft = 1 << (len(arr) - 1).bit_length()
    freqs = np.fft.rfftfreq(nfft, 1.0 / 16000.0)
    spec = np.fft.rfft(arr, nfft)
    tilt_db = rng.uniform(-5.0, 3.0)
    tilt = 10.0 ** ((tilt_db * (freqs / 7500.0)) / 20.0)
    return np.fft.irfft(spec * tilt, nfft)[: len(arr)]


def build_rir_pool(seed: int = 20261202) -> list[np.ndarray]:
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
        decay = np.exp(-np.arange(len(v)) / (rng.uniform(0.55, 1.8) * len(v)))
        v = v * decay
        v = v / (math.sqrt(float(np.sum(v * v))) + 1e-12)
        pool.append(v)
    return pool


def init_worker(rir_pool, board_noise, audioset_paths, speech_pool):
    global _LIB, _RIR_POOL, _BOARD_NOISE, _AUDIOSET_PATHS, _SPEECH_POOL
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
    _SPEECH_POOL = speech_pool


def run_frontend10(pcm: np.ndarray) -> np.ndarray:
    max_f = len(pcm) // 160 + 2
    out = np.empty((max_f, 40), dtype=np.uint16)
    n = _LIB.extract_esp_features(
        pcm.ctypes.data_as(ctypes.POINTER(ctypes.c_int16)),
        len(pcm),
        10,
        out.ctypes.data_as(ctypes.POINTER(ctypes.c_uint16)),
        max_f,
    )
    return out[: max(0, n)].copy()


def worker_clean_talk(task):
    count, seed = task
    rng = np.random.default_rng(seed)
    out = []
    for _ in range(count):
        total = int(rng.uniform(3.6, 5.2) * 16000)
        buf = rng.normal(0.0, 10.0 ** (rng.uniform(-78.0, -56.0) / 20.0) * 32768.0, size=total)
        pos = int(rng.uniform(0.05, 0.5) * 16000)
        while pos < total - 2400:
            p = _SPEECH_POOL[int(rng.integers(0, len(_SPEECH_POOL)))]
            try:
                seg = trim_speech(read_wav_s16(p), pad_samples=160).astype(np.float64)
                if rng.random() < 0.5:
                    seg = stretch_f64(seg, float(rng.uniform(0.85, 1.18)))
                seg = mild_tilt(seg, rng)
                cur = p95_hop_dbfs(seg)
                if cur > -90.0:
                    target = float(rng.uniform(-34.0, -10.0))
                    seg *= 10.0 ** ((target - cur) / 20.0)
                    n_copy = min(len(seg), total - pos)
                    buf[pos : pos + n_copy] += seg[:n_copy]
                    pos += n_copy + int(rng.uniform(0.02, 0.35) * 16000)
                else:
                    pos += 3200
            except Exception:
                pos += 3200
        if rng.random() < 0.25 and _AUDIOSET_PATHS:
            ap = _AUDIOSET_PATHS[int(rng.integers(0, len(_AUDIOSET_PATHS)))]
            try:
                a_pcm = read_wav_s16(ap).astype(np.float64)
                if len(a_pcm) >= 1600:
                    if len(a_pcm) < total:
                        a_pcm = np.tile(a_pcm, (total // len(a_pcm)) + 2)[:total]
                    else:
                        st = int(rng.integers(0, len(a_pcm) - total + 1))
                        a_pcm = a_pcm[st : st + total]
                    a_rms = math.sqrt(float(np.mean(a_pcm * a_pcm)) + 1e-12) / 32768.0
                    if a_rms > 1e-5:
                        a_pcm *= 10.0 ** ((rng.uniform(-55.0, -34.0) - 20.0 * math.log10(a_rms)) / 20.0)
                        buf += a_pcm
            except Exception:
                pass
        pcm = np.clip(buf, -32768, 32767).astype(np.int16)
        f10 = run_frontend10(pcm)
        if len(f10) >= 270:
            out.append(f10)
    return out


def worker_blob_pos_clean(task):
    path_str, repeats, seed = task
    rng = np.random.default_rng(seed)
    clean = read_wav_s16(Path(path_str))
    out = []
    for _ in range(repeats):
        seg = trim_speech(clean, pad_samples=640).astype(np.float64)
        if rng.random() < 0.55:
            seg = stretch_f64(seg, float(rng.uniform(0.84, 1.18)))
        seg = mild_tilt(seg, rng)
        cur = p95_hop_dbfs(seg)
        target = float(rng.uniform(-36.0, -12.0))
        if cur > -90.0:
            seg *= 10.0 ** ((target - cur) / 20.0)
        speech_s = len(seg) / 16000.0
        tail_s = float(rng.uniform(0.18, 0.30))
        min_lead_s = max(1.0, 2.85 - speech_s - tail_s)
        lead_s = float(rng.uniform(min_lead_s, min_lead_s + 0.45))
        lead = int(round(lead_s * 16000))
        tail = int(round(tail_s * 16000))
        total = lead + len(seg) + tail
        buf = rng.normal(0.0, 10.0 ** (rng.uniform(-76.0, -54.0) / 20.0) * 32768.0, size=total)
        buf[lead : lead + len(seg)] += seg
        pcm = np.clip(buf, -32768, 32767).astype(np.int16)
        f10 = run_frontend10(pcm)[-290:]
        for s in range(6):
            end = len(f10) - s
            if end >= 245:
                out.append(f10[:end])
    return out


def worker_blob_pos_board_pure(task):
    path_str, repeats, seed = task
    rng = np.random.default_rng(seed)
    clean = read_wav_s16(Path(path_str))
    out = []
    for _ in range(repeats):
        seg = trim_speech(clean, pad_samples=640).astype(np.float64)
        if rng.random() < 0.55:
            seg = stretch_f64(seg, float(rng.uniform(0.84, 1.18)))
        rir = _RIR_POOL[0 if rng.random() < 0.2 else int(rng.integers(0, len(_RIR_POOL)))]
        conv = np.convolve(seg, rir)
        cur = p95_hop_dbfs(conv)
        u = rng.random()
        if u < 0.72:
            target = float(rng.uniform(-41.5, -22.0))
        elif u < 0.88:
            target = float(rng.uniform(-44.5, -40.0))
        else:
            target = float(rng.uniform(-22.0, -15.0))
        if cur > -90.0:
            conv *= 10.0 ** ((target - cur) / 20.0)
        speech_s = len(conv) / 16000.0
        tail_s = float(rng.uniform(0.18, 0.30))
        min_lead_s = max(1.25, 2.85 - speech_s - tail_s)
        lead_s = float(rng.uniform(min_lead_s, min_lead_s + 0.50))
        lead = int(round(lead_s * 16000))
        tail = int(round(tail_s * 16000))
        total = lead + len(conv) + tail

        off = int(rng.integers(0, len(_BOARD_NOISE)))
        rolled = np.roll(_BOARD_NOISE, off).astype(np.float64)
        bg = np.tile(rolled, (total // len(rolled)) + 2)[:total]
        noise_db = float(rng.uniform(-52.5, -40.0))
        bg_rms = math.sqrt(float(np.mean(bg * bg)) + 1e-12) / 32768.0
        bg *= 10.0 ** ((noise_db - 20.0 * math.log10(max(bg_rms, 1e-6))) / 20.0)
        if target - noise_db < 3.5:
            conv *= 10.0 ** (((noise_db + float(rng.uniform(3.5, 8.0))) - target) / 20.0)
        bg[lead : lead + len(conv)] += conv
        pcm = np.clip(bg, -32768, 32767).astype(np.int16)
        f10 = run_frontend10(pcm)[-290:]
        for s in range(6):
            end = len(f10) - s
            if end >= 245:
                out.append(f10[:end])
    return out


def save_split(name: str, items: list):
    val_n = max(1, len(items) // 20)
    for folder, part in (("training", items[val_n:]), ("validation", items[:val_n])):
        d = OUT_10 / name / folder / "wakeword_mmap"
        d.parent.mkdir(parents=True, exist_ok=True)
        RaggedMmap.from_lists(str(d), part)
    (OUT_10 / name / "done").write_text("ok")


def main():
    t0 = time.time()
    rir_pool = build_rir_pool(20261202)
    board_noise = read_wav_s16(BOARD_CAPTURE / "board_noise.wav")
    audioset_paths = sorted((ROOT / "audioset_16k").glob("*.wav"))
    speech_pool = (
        sorted((BLOB_CLIPS / "neg").glob("*.wav"))
        + sorted((ROOT / "samples/diverse_neg").rglob("*.wav"))[:5000]
        + sorted((ROOT / "samples/kokoro_train_neg").rglob("*.wav"))
        + sorted((ROOT / "samples/piper_neg").rglob("*.wav"))[:5000]
    )
    pos_paths = sorted((BLOB_CLIPS / "pos").glob("*.wav"))

    with Pool(
        processes=min(32, os.cpu_count() or 16),
        initializer=init_worker,
        initargs=(rir_pool, board_noise, audioset_paths, speech_pool),
    ) as pool:
        if not (OUT_10 / "clean_talk_neg/done").exists():
            t1 = time.time()
            tasks = [(250, 500001 + i * 71) for i in range(64)]
            all_items = []
            for chunk in pool.imap(worker_clean_talk, tasks):
                all_items.extend(chunk)
            save_split("clean_talk_neg", all_items)
            print(f"Done clean_talk_neg: {len(all_items)} in {time.time() - t1:.1f}s", flush=True)

        if not (OUT_10 / "blob_pos_clean/done").exists():
            t1 = time.time()
            tasks = [(str(p), 40, 600001 + i * 83) for i, p in enumerate(pos_paths)]
            all_items = []
            for chunk in pool.imap(worker_blob_pos_clean, tasks, chunksize=4):
                all_items.extend(chunk)
            save_split("blob_pos_clean", all_items)
            print(f"Done blob_pos_clean: {len(all_items)} in {time.time() - t1:.1f}s", flush=True)

        if not (OUT_10 / "blob_pos_board_pure/done").exists():
            t1 = time.time()
            tasks = [(str(p), 60, 700001 + i * 89) for i, p in enumerate(pos_paths)]
            all_items = []
            for chunk in pool.imap(worker_blob_pos_board_pure, tasks, chunksize=4):
                all_items.extend(chunk)
            save_split("blob_pos_board_pure", all_items)
            print(f"Done blob_pos_board_pure: {len(all_items)} in {time.time() - t1:.1f}s", flush=True)

    print(f"ALL_R2_DELTA_DONE in {time.time() - t0:.1f}s", flush=True)


if __name__ == "__main__":
    main()
