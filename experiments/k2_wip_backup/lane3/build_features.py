import ctypes
import json
import math
import os
import shutil
import time
import wave
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

os.environ["OMP_NUM_THREADS"] = "1"
os.environ["OPENBLAS_NUM_THREADS"] = "1"
os.environ["MKL_NUM_THREADS"] = "1"

import numpy as np
from mmap_ninja.ragged import RaggedMmap
from scipy.signal import butter, fftconvolve, sosfilt

ROOT = Path("/workspace/slate")
WORK = Path("/tmp/lane3-neon-76a9391d")
FEAT_ROOT = WORK / "features"
KOKORO_ROOT = WORK / "kokoro_wavs"
BLOB_POS_DIR = ROOT / ".local/sprint3/train-blob-clips/pos"
BLOB_NEG_DIR = ROOT / ".local/sprint3/train-blob-clips/neg"
BOARD_DIR = ROOT / ".local/sprint3/board-capture"
LIB_PATH = str(WORK / "libmicrofe.so")

VAL_VOICES = {"af_sky", "am_echo", "bf_isabella", "bm_fable"}

_LIB = None
_RIR_NORM = None
_NOISE_POOL = None
_PREFIX_CLIPS = None
_CMD_CLIPS = None
_TALK_CLIPS = None


def read_wav_i16(path: Path) -> np.ndarray:
    with wave.open(str(path), "rb") as w:
        return np.frombuffer(w.readframes(w.getnframes()), dtype="<i2").copy()


def _init_worker(prefix_paths, cmd_paths, talk_paths):
    global _LIB, _RIR_NORM, _NOISE_POOL, _PREFIX_CLIPS, _CMD_CLIPS, _TALK_CLIPS
    _LIB = ctypes.CDLL(LIB_PATH)
    _LIB.extract_features_10ms.argtypes = [
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_void_p,
        ctypes.c_int,
    ]
    _LIB.extract_features_10ms.restype = ctypes.c_int

    rir = read_wav_i16(BOARD_DIR / "board_rir.wav").astype(np.float64) / 32768.0
    _RIR_NORM = rir / (math.sqrt(float(np.sum(rir * rir))) + 1e-12)
    _NOISE_POOL = read_wav_i16(BOARD_DIR / "board_noise.wav").astype(np.float64)
    _PREFIX_CLIPS = [read_wav_i16(Path(p)) for p in prefix_paths]
    _CMD_CLIPS = [read_wav_i16(Path(p)) for p in cmd_paths]
    _TALK_CLIPS = [read_wav_i16(Path(p)) for p in talk_paths]


def extract_u16(pcm_i16: np.ndarray) -> np.ndarray:
    arr = np.ascontiguousarray(pcm_i16, dtype=np.int16)
    max_f = len(arr) // 160 + 4
    out = np.zeros((max_f, 40), dtype=np.uint16)
    n = _LIB.extract_features_10ms(arr.ctypes.data, len(arr), out.ctypes.data, max_f)
    if n <= 0:
        return np.zeros((0, 40), dtype=np.uint16)
    return out[:n].copy()


def p95_hop_dbfs(pcm_f: np.ndarray) -> float:
    n = (len(pcm_f) // 160) * 160
    if n == 0:
        return -120.0
    frames = pcm_f[:n].reshape(-1, 160)
    db = 20.0 * np.log10(np.sqrt(np.mean(frames * frames, axis=1)) / 32768.0 + 1e-6)
    return float(np.percentile(db, 95))


def find_bounds_samples(pcm_i16: np.ndarray) -> tuple[int, int]:
    arr = pcm_i16.astype(np.float64)
    n = len(arr) // 160
    if n < 4:
        return 0, len(arr)
    frames = arr[: n * 160].reshape(n, 160)
    db = 20.0 * np.log10(np.sqrt(np.mean(frames * frames, axis=1)) / 32768.0 + 1e-6)
    peak = float(np.max(db))
    active_s = np.where(db > peak - 30.0)[0]
    active_e = np.where(db > peak - 34.0)[0]
    if len(active_s) == 0 or len(active_e) == 0:
        return 0, len(arr)
    s_f = max(0, int(active_s[0]) - 1)
    e_f = min(n, int(active_e[-1]) + 2)
    return s_f * 160, e_f * 160


def stretch_pcm(pcm: np.ndarray, rate: float) -> np.ndarray:
    if abs(rate - 1.0) < 1e-3 or len(pcm) < 64:
        return pcm.astype(np.float64)
    out_len = max(160, int(round(len(pcm) / rate)))
    xs = np.linspace(0.0, len(pcm) - 1, out_len, dtype=np.float64)
    return np.interp(xs, np.arange(len(pcm)), pcm.astype(np.float64))


def random_eq(sig: np.ndarray, rng: np.random.Generator) -> np.ndarray:
    if len(sig) < 128:
        return sig
    mode = int(rng.integers(0, 4))
    if mode == 0:
        alpha = float(rng.uniform(-0.35, 0.35))
        out = sig.copy()
        out[1:] = sig[1:] - alpha * sig[:-1]
        return out
    if mode == 1:
        cutoff = float(rng.uniform(3200.0, 6800.0))
        sos = butter(2, cutoff / 8000.0, btype="low", output="sos")
        mix = float(rng.uniform(0.3, 0.9))
        return (1.0 - mix) * sig + mix * sosfilt(sos, sig)
    if mode == 2:
        cutoff = float(rng.uniform(160.0, 450.0))
        sos = butter(2, cutoff / 8000.0, btype="high", output="sos")
        mix = float(rng.uniform(0.25, 0.8))
        return (1.0 - mix) * sig + mix * sosfilt(sos, sig)
    return sig


def apply_channel(
    speech_f: np.ndarray,
    rng: np.random.Generator,
    lead_s: float,
    tail_s: float,
    is_pos: bool,
) -> tuple[np.ndarray, int]:
    u = float(rng.random())
    if u < 0.55:
        rir = _RIR_NORM
        if rng.random() < 0.45:
            speech_f = random_eq(speech_f, rng)
        conv = fftconvolve(speech_f, rir)
    elif u < 0.85:
        rir = _RIR_NORM.copy()
        delay = int(rng.integers(80, 480))
        gain_ref = float(rng.uniform(0.08, 0.32))
        if delay < len(rir):
            rir[delay:] += gain_ref * rir[:-delay]
        rir = rir / (math.sqrt(float(np.sum(rir * rir))) + 1e-12)
        if rng.random() < 0.55:
            speech_f = random_eq(speech_f, rng)
        conv = fftconvolve(speech_f, rir)
    else:
        mix_clean = float(rng.uniform(0.3, 1.0))
        conv_b = fftconvolve(speech_f, _RIR_NORM)
        padded = np.zeros_like(conv_b)
        padded[160 : 160 + len(speech_f)] = speech_f
        conv = mix_clean * padded + (1.0 - mix_clean) * conv_b

    cond = float(rng.random())
    if cond < 0.45:
        speech_db = float(rng.uniform(-36.0, -27.5))
        noise_db = float(rng.uniform(-50.5, -43.5))
    elif cond < 0.72:
        speech_db = float(rng.uniform(-44.5, -35.5))
        noise_db = float(rng.uniform(-53.5, -47.0))
    elif cond < 0.87:
        speech_db = float(rng.uniform(-27.5, -19.5))
        noise_db = float(rng.uniform(-50.0, -42.5))
    else:
        speech_db = float(rng.uniform(-35.5, -27.0))
        noise_db = float(rng.uniform(-43.5, -37.5))

    if is_pos and speech_db - noise_db < 4.5:
        noise_db = speech_db - float(rng.uniform(4.5, 9.0))

    cur_p95 = p95_hop_dbfs(np.clip(conv, -32768.0, 32767.0))
    gain = 10.0 ** ((speech_db - cur_p95) / 20.0) if cur_p95 > -90.0 else 1.0
    speech_scaled = conv * gain

    lead = int(round(lead_s * 16000))
    tail = int(round(tail_s * 16000))
    total = lead + len(speech_scaled) + tail

    offset = int(rng.integers(0, len(_NOISE_POOL)))
    rolled = np.roll(_NOISE_POOL, offset)
    repeats = (total // len(rolled)) + 2
    bg = np.tile(rolled, repeats)[:total].astype(np.float64)
    bg_rms = math.sqrt(float(np.mean(bg * bg)) + 1e-12) / 32768.0
    bg_db = 20.0 * math.log10(max(bg_rms, 1e-6))
    bg *= 10.0 ** ((noise_db - bg_db) / 20.0)

    if rng.random() < 0.14 and _TALK_CLIPS:
        tclip = _TALK_CLIPS[int(rng.integers(0, len(_TALK_CLIPS)))].astype(np.float64)
        tconv = fftconvolve(tclip, _RIR_NORM)
        t_rep = (total // len(tconv)) + 2
        t_bg = np.tile(tconv, t_rep)
        t_off = int(rng.integers(0, max(1, len(t_bg) - total)))
        t_seg = t_bg[t_off : t_off + total]
        t_rms = math.sqrt(float(np.mean(t_seg * t_seg)) + 1e-12) / 32768.0
        t_db = 20.0 * math.log10(max(t_rms, 1e-6))
        target_t_db = speech_db - float(rng.uniform(12.0, 22.0))
        bg += t_seg * (10.0 ** ((target_t_db - t_db) / 20.0))

    bg[lead : lead + len(speech_scaled)] += speech_scaled
    pcm_out = np.clip(np.round(bg), -32768, 32767).astype(np.int16)
    return pcm_out, lead


def splice_no_t(raw: np.ndarray, rng: np.random.Generator) -> np.ndarray | None:
    s, e = find_bounds_samples(raw)
    span = e - s
    if span < 5600:
        return None
    trim_ms = float(rng.uniform(85.0, 155.0))
    trim_n = int(round(trim_ms * 16.0))
    cut = e - trim_n
    if cut - s < 4200:
        cut = s + max(3600, int(span * 0.68))
    seg = raw[max(0, s - 320) : cut].astype(np.float64)
    fade_n = min(len(seg) // 3, int(round(float(rng.uniform(25.0, 48.0)) * 16.0)))
    if fade_n > 32:
        t = np.linspace(0.0, 1.0, fade_n, dtype=np.float64)
        env = 0.5 * (1.0 + np.cos(math.pi * t))
        seg[-fade_n:] *= env
    return seg


def splice_prefix_slate(raw: np.ndarray, rng: np.random.Generator) -> np.ndarray | None:
    s, e = find_bounds_samples(raw)
    span = e - s
    if span < 5600:
        return None
    arr = raw.astype(np.float64)
    lo = s + int(span * 0.25)
    hi = s + int(span * 0.60)
    win = 320
    best_pos = s + int(span * 0.42)
    best_e = 1e18
    for pos in range(lo, max(lo + 1, hi - win), 80):
        en = float(np.mean(arr[pos : pos + win] ** 2))
        if en < best_e:
            best_e = en
            best_pos = pos + win // 2

    slate_part = arr[best_pos : min(len(arr), e + 320)].copy()
    if len(slate_part) < 2400:
        return None
    fade_in = min(160, len(slate_part) // 4)
    slate_part[:fade_in] *= np.linspace(0.0, 1.0, fade_in)

    if rng.random() < 0.24 or not _PREFIX_CLIPS:
        return slate_part

    p_raw = _PREFIX_CLIPS[int(rng.integers(0, len(_PREFIX_CLIPS)))]
    ps, pe = find_bounds_samples(p_raw)
    p_seg = p_raw[max(0, ps - 160) : min(len(p_raw), pe + 160)].astype(np.float64)
    if len(p_seg) < 800:
        return slate_part
    s_rms = math.sqrt(float(np.mean(slate_part**2)) + 1e-9)
    p_rms = math.sqrt(float(np.mean(p_seg**2)) + 1e-9)
    p_seg = p_seg * (s_rms / p_rms) * float(rng.uniform(0.75, 1.25))
    fade_out = min(160, len(p_seg) // 4)
    p_seg[-fade_out:] *= np.linspace(1.0, 0.0, fade_out)
    gap = np.zeros(int(round(float(rng.uniform(0.0, 95.0)) * 16.0)), dtype=np.float64)
    return np.concatenate([p_seg, gap, slate_part])


def process_task(task: dict) -> list[np.ndarray]:
    kind = task["kind"]
    path = Path(task["path"])
    repeats = int(task["repeats"])
    seed = int(task["seed"])
    rng = np.random.default_rng(seed)
    out_specs: list[np.ndarray] = []

    if kind == "noise_only":
        for _ in range(repeats):
            dur_s = float(rng.uniform(2.2, 3.0))
            total = int(round(dur_s * 16000))
            offset = int(rng.integers(0, len(_NOISE_POOL)))
            rolled = np.roll(_NOISE_POOL, offset)
            bg = np.tile(rolled, (total // len(rolled)) + 2)[:total].astype(np.float64)
            bg_rms = math.sqrt(float(np.mean(bg * bg)) + 1e-12) / 32768.0
            bg_db = 20.0 * math.log10(max(bg_rms, 1e-6))
            target_db = float(rng.uniform(-56.0, -35.0))
            bg *= 10.0 ** ((target_db - bg_db) / 20.0)
            pcm = np.clip(np.round(bg), -32768, 32767).astype(np.int16)
            feat = extract_u16(pcm)
            if len(feat) >= 200:
                out_specs.append(feat)
        return out_specs

    raw = read_wav_i16(path)
    if len(raw) < 1600:
        return out_specs

    for _ in range(repeats):
        rate = float(rng.uniform(0.82, 1.22)) if rng.random() < 0.65 else 1.0
        lead_s = float(rng.uniform(1.35, 1.85))

        if kind == "pos":
            s, e = find_bounds_samples(raw)
            trimmed = raw[max(0, s - 480) : min(len(raw), e + 480)]
            stretched = stretch_pcm(trimmed, rate)
            wake_end_samples = len(stretched) - int(round(480 / rate))
            wake_end_samples = max(1600, min(len(stretched), wake_end_samples))
            if rng.random() < 0.35 and _CMD_CLIPS:
                c_raw = _CMD_CLIPS[int(rng.integers(0, len(_CMD_CLIPS)))]
                cs, ce = find_bounds_samples(c_raw)
                c_seg = c_raw[max(0, cs - 80) : min(len(c_raw), ce + 320)].astype(np.float64)
                w_rms = math.sqrt(float(np.mean(stretched**2)) + 1e-9)
                c_rms = math.sqrt(float(np.mean(c_seg**2)) + 1e-9)
                c_seg = c_seg * (w_rms / c_rms) * float(rng.uniform(0.75, 1.20))
                gap_n = int(round(float(rng.uniform(15.0, 170.0)) * 16.0))
                speech_in = np.concatenate([stretched, np.zeros(gap_n), c_seg])
            else:
                speech_in = stretched
            pcm, lead = apply_channel(speech_in, rng, lead_s, 0.5, True)
            feat = extract_u16(pcm)
            end_frame = (lead + 160 + wake_end_samples) // 160
            offset = int(rng.integers(2, 25))
            cut_f = min(len(feat), max(195, end_frame + offset))
            if cut_f >= 190:
                out_specs.append(feat[:cut_f])

        elif kind == "splice_no_t":
            seg = splice_no_t(raw, rng)
            if seg is None:
                continue
            stretched = stretch_pcm(seg, rate)
            pcm, lead = apply_channel(stretched, rng, lead_s, 0.55, False)
            feat = extract_u16(pcm)
            end_frame = (lead + 160 + len(stretched)) // 160
            offset = int(rng.integers(1, 25))
            cut_f = min(len(feat), max(195, end_frame + offset))
            if cut_f >= 190:
                out_specs.append(feat[:cut_f])

        elif kind == "splice_prefix":
            seg = splice_prefix_slate(raw, rng)
            if seg is None:
                continue
            stretched = stretch_pcm(seg, rate)
            pcm, lead = apply_channel(stretched, rng, lead_s, 0.55, False)
            feat = extract_u16(pcm)
            end_frame = (lead + 160 + len(stretched)) // 160
            offset = int(rng.integers(1, 25))
            cut_f = min(len(feat), max(195, end_frame + offset))
            if cut_f >= 190:
                out_specs.append(feat[:cut_f])

        elif kind == "splice_early":
            s, e = find_bounds_samples(raw)
            trimmed = raw[max(0, s - 480) : min(len(raw), e + 480)]
            stretched = stretch_pcm(trimmed, rate)
            wake_end_samples = max(1600, len(stretched) - int(round(480 / rate)))
            pcm, lead = apply_channel(stretched, rng, lead_s, 1.1, False)
            feat = extract_u16(pcm)
            end_frame = (lead + 160 + wake_end_samples) // 160
            if rng.random() < 0.75:
                back = int(rng.integers(12, 34))
                cut_f = end_frame - back
            else:
                fwd = int(rng.integers(45, 95))
                cut_f = end_frame + fwd
            if 185 <= cut_f <= len(feat):
                out_specs.append(feat[:cut_f])

        elif kind == "neg_hard":
            s, e = find_bounds_samples(raw)
            trimmed = raw[max(0, s - 480) : min(len(raw), e + 480)]
            stretched = stretch_pcm(trimmed, rate)
            end_samples = max(1600, len(stretched) - int(round(480 / rate)))
            pcm, lead = apply_channel(stretched, rng, lead_s, 0.55, False)
            feat = extract_u16(pcm)
            end_frame = (lead + 160 + end_samples) // 160
            offset = int(rng.integers(1, 26))
            cut_f = min(len(feat), max(195, end_frame + offset))
            if cut_f >= 190:
                out_specs.append(feat[:cut_f])

        elif kind == "talk":
            stretched = stretch_pcm(raw, rate)
            pcm, _ = apply_channel(stretched, rng, 1.4, 0.6, False)
            feat = extract_u16(pcm)
            if len(feat) >= 210:
                out_specs.append(feat)

    return out_specs


def write_mmap(out_dir: Path, specs: list[np.ndarray]):
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    if not specs:
        return
    RaggedMmap.from_lists(str(out_dir), specs)


def build_group(
    name: str,
    split: str,
    tasks: list[dict],
    pool: ProcessPoolExecutor,
) -> int:
    t0 = time.time()
    all_specs: list[np.ndarray] = []
    for batch in pool.map(process_task, tasks, chunksize=8):
        all_specs.extend(batch)
    target = FEAT_ROOT / name / split / f"{name}_mmap"
    write_mmap(target, all_specs)
    dt = time.time() - t0
    print(f"{name:18s} {split:10s}: {len(all_specs):6d} specs in {dt:.1f}s", flush=True)
    return len(all_specs)


def voice_of(path: Path) -> str:
    stem = path.stem
    parts = stem.rsplit("_", 1)
    return parts[0]


def main():
    if FEAT_ROOT.exists():
        shutil.rmtree(FEAT_ROOT)
    FEAT_ROOT.mkdir(parents=True, exist_ok=True)

    prefix_paths = [str(p) for p in sorted((KOKORO_ROOT / "prefix_words").glob("*.wav"))]
    cmd_paths = [str(p) for p in sorted((KOKORO_ROOT / "cmd_tails").glob("*.wav"))]
    talk_paths = [str(p) for p in sorted((KOKORO_ROOT / "talk").glob("*.wav"))]

    blob_pos = sorted(BLOB_POS_DIR.glob("*.wav"))
    blob_neg = sorted(BLOB_NEG_DIR.glob("*.wav"))
    kok_pos = sorted((KOKORO_ROOT / "pos").glob("*.wav"))
    kok_pos_tr = [p for p in kok_pos if voice_of(p) not in VAL_VOICES]
    kok_pos_va = [p for p in kok_pos if voice_of(p) in VAL_VOICES]

    kok_neg_tr = []
    kok_neg_va = []
    for cat in ("neg_no_t", "neg_onset", "neg_prefix", "neg_conf"):
        for p in sorted((KOKORO_ROOT / cat).glob("*.wav")):
            if voice_of(p) in VAL_VOICES:
                kok_neg_va.append(p)
            else:
                kok_neg_tr.append(p)

    seed_counter = [10000]

    def make_tasks(paths, kind, repeats):
        ts = []
        for p in paths:
            seed_counter[0] += 1
            ts.append({"path": str(p), "kind": kind, "repeats": repeats, "seed": seed_counter[0]})
        return ts

    summary = {}
    with ProcessPoolExecutor(
        max_workers=28,
        initializer=_init_worker,
        initargs=(prefix_paths, cmd_paths, talk_paths),
    ) as pool:
        summary["pos_blob_train"] = build_group(
            "pos_blob", "training", make_tasks(blob_pos, "pos", 64), pool
        )
        summary["pos_kokoro_train"] = build_group(
            "pos_kokoro", "training", make_tasks(kok_pos_tr, "pos", 14), pool
        )
        summary["pos_kokoro_val"] = build_group(
            "pos_kokoro", "validation", make_tasks(kok_pos_va, "pos", 6), pool
        )

        no_t_tr = make_tasks(blob_pos, "splice_no_t", 30) + make_tasks(kok_pos_tr, "splice_no_t", 6)
        no_t_va = make_tasks(kok_pos_va, "splice_no_t", 4)
        summary["neg_splice_no_t_train"] = build_group("neg_splice_no_t", "training", no_t_tr, pool)
        summary["neg_splice_no_t_val"] = build_group("neg_splice_no_t", "validation", no_t_va, pool)

        pref_tr = make_tasks(blob_pos, "splice_prefix", 24) + make_tasks(
            kok_pos_tr, "splice_prefix", 5
        )
        pref_va = make_tasks(kok_pos_va, "splice_prefix", 3)
        summary["neg_splice_prefix_train"] = build_group(
            "neg_splice_prefix", "training", pref_tr, pool
        )
        summary["neg_splice_prefix_val"] = build_group(
            "neg_splice_prefix", "validation", pref_va, pool
        )

        early_tr = make_tasks(blob_pos, "splice_early", 20) + make_tasks(
            kok_pos_tr, "splice_early", 3
        )
        summary["neg_splice_early_train"] = build_group(
            "neg_splice_early", "training", early_tr, pool
        )

        summary["neg_blob_hard_train"] = build_group(
            "neg_blob_hard", "training", make_tasks(blob_neg, "neg_hard", 34), pool
        )

        summary["neg_kokoro_hard_train"] = build_group(
            "neg_kokoro_hard", "training", make_tasks(kok_neg_tr, "neg_hard", 6), pool
        )
        summary["neg_kokoro_hard_val"] = build_group(
            "neg_kokoro_hard", "validation", make_tasks(kok_neg_va, "neg_hard", 2), pool
        )

        talk_tr = make_tasks([Path(p) for p in talk_paths], "talk", 12)
        summary["neg_talk_board_train"] = build_group("neg_talk_board", "training", talk_tr, pool)

        noise_tasks = [
            {"path": "", "kind": "noise_only", "repeats": 25, "seed": 99000 + i} for i in range(28)
        ]
        summary["neg_noise_only_train"] = build_group(
            "neg_noise_only", "training", noise_tasks, pool
        )

    (FEAT_ROOT / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    print("SUMMARY:", json.dumps(summary))


if __name__ == "__main__":
    main()
