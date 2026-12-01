import argparse
import json
import math
import time
from pathlib import Path

import numpy as np
from slate.wake_replay import (
    BOARD_ARENA_LIMIT,
    ReplayHost,
    load_trace_file,
    read_wav_int16,
)

ROOT = Path(__file__).resolve().parents[1]
FORBIDDEN_DECOYS = {"hey Siri", "hey Google", "Alexa", "today's date", "hey there"}


def p95_hop_dbfs(pcm: np.ndarray) -> float:
    arr = pcm.astype(np.float64)
    n = (len(arr) // 160) * 160
    if n == 0:
        return -120.0
    frames = arr[:n].reshape(-1, 160)
    db = 20.0 * np.log10(np.sqrt(np.mean(frames * frames, axis=1)) / 32768.0 + 1e-6)
    return float(np.percentile(db, 95))


def stretch_pcm(pcm: np.ndarray, rate: float) -> np.ndarray:
    if abs(rate - 1.0) < 1e-3 or len(pcm) < 32:
        return pcm
    out_len = max(160, int(round(len(pcm) / rate)))
    xs = np.linspace(0.0, len(pcm) - 1, out_len, dtype=np.float64)
    return np.clip(np.interp(xs, np.arange(len(pcm)), pcm), -32768, 32767).astype(
        np.int16
    )


def hf_shelf_float(pcm: np.ndarray, cut_db: float, f0: float = 3200.0) -> np.ndarray:
    if abs(cut_db) < 1e-3 or len(pcm) < 32:
        return pcm.astype(np.float64)
    arr = pcm.astype(np.float64)
    n = len(arr)
    spec = np.fft.rfft(arr)
    freqs = np.fft.rfftfreq(n, 1.0 / 16000.0)
    weight = 1.0 / (1.0 + (freqs / f0) ** 2)
    gain_lin = 10.0 ** ((cut_db * (1.0 - weight)) / 20.0)
    return np.fft.irfft(spec * gain_lin, n)


def apply_board_channel(
    clean_pcm: np.ndarray,
    rir_norm: np.ndarray,
    noise_pool: np.ndarray,
    rng: np.random.Generator,
    target_speech_p95_db: float = -33.0,
    target_noise_rms_db: float = -46.5,
    lead_s: float = 1.6,
    tail_s: float = 1.0,
) -> np.ndarray:
    conv = np.convolve(clean_pcm.astype(np.float64), rir_norm)
    cur_p95 = p95_hop_dbfs(np.clip(conv, -32768, 32767).astype(np.int16))
    gain = 10.0 ** ((target_speech_p95_db - cur_p95) / 20.0) if cur_p95 > -90 else 1.0
    speech = conv * gain

    lead = int(round(lead_s * 16000))
    tail = int(round(tail_s * 16000))
    total = lead + len(speech) + tail

    offset = int(rng.integers(0, max(1, len(noise_pool))))
    rolled = np.roll(noise_pool, offset)
    repeats = (total // len(rolled)) + 2
    bg = np.tile(rolled, repeats)[:total].astype(np.float64)
    bg_rms = math.sqrt(float(np.mean(bg * bg)) + 1e-12) / 32768.0
    bg_db = 20.0 * math.log10(max(bg_rms, 1e-6))
    bg *= 10.0 ** ((target_noise_rms_db - bg_db) / 20.0)

    bg[lead : lead + len(speech)] += speech
    return np.clip(bg, -32768, 32767).astype(np.int16)


def run_pcm_clip(
    host: ReplayHost, pcm: np.ndarray, step_ms: int, mic_gain_scale: float = 1.0
) -> tuple[bool, int, int]:
    if abs(mic_gain_scale - 1.0) > 1e-4:
        pcm = np.clip(pcm.astype(np.float64) * mic_gain_scale, -32768, 32767).astype(
            np.int16
        )
    hop_n = step_ms * 16
    host.reset()
    hops = [
        (True, False, pcm[i : i + hop_n].tolist())
        for i in range(0, len(pcm) - hop_n + 1, hop_n)
    ]
    rep = host.replay_pcm(hops)
    heard = any(r[5] for r in rep)
    max_prob = max((r[3] for r in rep), default=0)
    max_avg = 255 if heard else max((r[4] for r in rep), default=0)
    return heard, max_prob, max_avg


def eval_live_trace(
    host: ReplayHost,
    trace_path: Path,
    model_path: Path,
    cutoff: int,
    window: int,
    warmup: int,
    step_ms: int,
    mic_gain_scale: float = 1.0,
) -> dict:
    session = load_trace_file(trace_path)
    ep = session.epochs[0]
    host.set_step_ms(step_ms)
    info = host.load(model_path, cutoff=cutoff, window=window, warmup=warmup)

    if step_ms == 10 and abs(mic_gain_scale - 1.0) <= 1e-4:
        replayed = host.replay_features(
            [(h.valid, True, h.speaking, h.features) for h in ep.hops]
        )
        timed = [
            (h.timestamp, prob, 255 if heard else avg, heard)
            for h, (_, _, prob, avg, heard) in zip(ep.hops, replayed, strict=True)
        ]
    else:
        raw_pcm = np.array([s for h in ep.hops for s in (h.pcm or [])], dtype=np.int16)
        if abs(mic_gain_scale - 1.0) > 1e-4:
            raw_pcm = np.clip(
                raw_pcm.astype(np.float64) * mic_gain_scale, -32768, 32767
            ).astype(np.int16)
        hop_n = step_ms * 16
        t0 = ep.hops[0].timestamp
        dt = step_ms / 1000.0
        hops = [
            (True, False, raw_pcm[i : i + hop_n].tolist())
            for i in range(0, len(raw_pcm) - hop_n + 1, hop_n)
        ]
        host.reset()
        rep = host.replay_pcm(hops)
        timed = [
            (t0 + idx * dt, r[3], 255 if r[5] else r[4], r[5])
            for idx, r in enumerate(rep)
        ]

    wake_hits = 0
    wake_avgs = []
    decoy_hits = 0
    decoy_avgs = []
    forbidden_hits = []
    for idx, t in enumerate(session.trials):
        s_t = float(t["started"])
        e_t = float(t["ended"]) + 1.5
        if idx + 1 < len(session.trials):
            e_t = min(e_t, float(session.trials[idx + 1]["started"]))
        win = [r for r in timed if s_t <= r[0] <= e_t]
        heard = any(r[3] for r in win)
        best_avg = max((r[2] for r in win), default=0)
        if t["kind"] == "wake":
            wake_hits += int(heard)
            wake_avgs.append(best_avg)
        else:
            decoy_hits += int(heard)
            decoy_avgs.append(best_avg)
            if heard and t["text"] in FORBIDDEN_DECOYS:
                forbidden_hits.append(t["text"])

    w_n = max(1, len(wake_avgs))
    d_n = max(1, len(decoy_avgs))
    margin = (min(wake_avgs, default=0) - max(decoy_avgs, default=255)) / 255.0
    return {
        "model_size": info["model_size"],
        "stride": info["stride"],
        "arena_used": info["arena_used"],
        "live_wake_recall": round(wake_hits / w_n, 4),
        "live_decoy_far": round(decoy_hits / d_n, 4),
        "live_forbidden_hits": sorted(set(forbidden_hits)),
        "live_min_wake_score": round(min(wake_avgs, default=0) / 255.0, 4),
        "live_max_decoy_score": round(max(decoy_avgs, default=0) / 255.0, 4),
        "live_margin": round(margin, 4),
    }


def eval_heldout_and_stress(
    host: ReplayHost,
    manifest_path: Path,
    board_capture_dir: Path,
    step_ms: int,
    mic_gain_scale: float = 1.0,
) -> dict:
    manifest = json.loads(manifest_path.read_text())
    clips_dir = manifest_path.parent
    rir = (
        read_wav_int16(board_capture_dir / "board_rir.wav").astype(np.float64) / 32768.0
    )
    rir_norm = rir / (math.sqrt(float(np.sum(rir * rir))) + 1e-12)
    noise_pool = read_wav_int16(board_capture_dir / "board_noise.wav")

    rng = np.random.default_rng(20261201)
    wake_avgs = []
    wake_hits = 0
    for item in manifest["wake"]:
        clean = read_wav_int16(clips_dir / item["file"])
        ch_pcm = apply_board_channel(clean, rir_norm, noise_pool, rng, -33.0, -46.5)
        heard, _, avg = run_pcm_clip(host, ch_pcm, step_ms, mic_gain_scale)
        wake_hits += int(heard)
        wake_avgs.append(avg)

    decoy_avgs = []
    decoy_hits = 0
    forbidden = []
    for item in manifest["decoys"]:
        clean = read_wav_int16(clips_dir / item["file"])
        ch_pcm = apply_board_channel(clean, rir_norm, noise_pool, rng, -31.5, -46.5)
        heard, _, avg = run_pcm_clip(host, ch_pcm, step_ms, mic_gain_scale)
        decoy_hits += int(heard)
        decoy_avgs.append(avg)
        if heard and item["text"] in FORBIDDEN_DECOYS:
            forbidden.append(item["text"])

    talk_chunks = []
    for item in manifest["talk"]:
        clean = read_wav_int16(clips_dir / item["file"])
        ch_pcm = apply_board_channel(
            clean, rir_norm, noise_pool, rng, -32.0, -46.5, lead_s=0.3, tail_s=0.3
        )
        talk_chunks.append(ch_pcm)
    talk_stream = np.concatenate(talk_chunks)
    if abs(mic_gain_scale - 1.0) > 1e-4:
        talk_stream = np.clip(
            talk_stream.astype(np.float64) * mic_gain_scale, -32768, 32767
        ).astype(np.int16)
    hop_n = step_ms * 16
    host.reset()
    talk_rep = host.replay_pcm(
        [
            (True, False, talk_stream[i : i + hop_n].tolist())
            for i in range(0, len(talk_stream) - hop_n + 1, hop_n)
        ]
    )
    talk_false_accepts = sum(1 for r in talk_rep if r[5])

    rng_stress = np.random.default_rng(20261202)
    stress_hits = 0
    stress_total = 0
    for item in manifest["wake"]:
        clean = read_wav_int16(clips_dir / item["file"])
        conds = [
            apply_board_channel(clean, rir_norm, noise_pool, rng_stress, -41.5, -49.5),
            apply_board_channel(clean, rir_norm, noise_pool, rng_stress, -23.0, -46.0),
            apply_board_channel(clean, rir_norm, noise_pool, rng_stress, -32.5, -39.5),
            apply_board_channel(
                stretch_pcm(clean, 0.88 if stress_total % 2 == 0 else 1.14),
                rir_norm,
                noise_pool,
                rng_stress,
                -33.5,
                -46.5,
            ),
        ]
        for c_pcm in conds:
            heard, _, _ = run_pcm_clip(host, c_pcm, step_ms, mic_gain_scale)
            stress_hits += int(heard)
            stress_total += 1

    heldout_cap_wakes = {"wake_02.wav", "wake_07.wav", "wake_13.wav", "wake_15.wav"}
    heldout_cap_decoys = {"decoy_01.wav", "decoy_03.wav", "decoy_06.wav"}
    cap_wakes = sorted(board_capture_dir.glob("wake_*.wav"))
    cap_decoys = sorted(board_capture_dir.glob("decoy_*.wav"))
    cap_w_hits = 0
    cap_ho_w_hits = 0
    cap_ho_w_n = 0
    for p in cap_wakes:
        raw = read_wav_int16(p)
        padded = np.concatenate(
            [np.tile(noise_pool, 2)[:24000], raw, np.tile(noise_pool, 2)[:12000]]
        )
        h_ok, _, _ = run_pcm_clip(host, padded, step_ms, mic_gain_scale)
        cap_w_hits += int(h_ok)
        if p.name in heldout_cap_wakes:
            cap_ho_w_hits += int(h_ok)
            cap_ho_w_n += 1
    cap_d_hits = 0
    cap_ho_d_hits = 0
    cap_ho_d_n = 0
    for p in cap_decoys:
        raw = read_wav_int16(p)
        padded = np.concatenate(
            [np.tile(noise_pool, 2)[:24000], raw, np.tile(noise_pool, 2)[:12000]]
        )
        h_ok, _, _ = run_pcm_clip(host, padded, step_ms, mic_gain_scale)
        cap_d_hits += int(h_ok)
        if p.name in heldout_cap_decoys:
            cap_ho_d_hits += int(h_ok)
            cap_ho_d_n += 1

    decoy_safety_margin = (
        min(wake_avgs, default=0) - max(decoy_avgs, default=255)
    ) / 255.0
    return {
        "heldout24_recall": round(wake_hits / max(1, len(wake_avgs)), 4),
        "heldout40_decoy_far": round(decoy_hits / max(1, len(decoy_avgs)), 4),
        "heldout_forbidden_hits": sorted(set(forbidden)),
        "heldout_min_wake_score": round(min(wake_avgs, default=0) / 255.0, 4),
        "heldout_max_decoy_score": round(max(decoy_avgs, default=0) / 255.0, 4),
        "decoy_safety_margin": round(decoy_safety_margin, 4),
        "talk_false_accepts": talk_false_accepts,
        "stress96_recall": round(stress_hits / max(1, stress_total), 4),
        "capture16_recall": round(cap_w_hits / max(1, len(cap_wakes)), 4),
        "capture8_decoy_far": round(cap_d_hits / max(1, len(cap_decoys)), 4),
        "capture_heldout4_recall": round(cap_ho_w_hits / max(1, cap_ho_w_n), 4),
        "capture_heldout3_decoy_far": round(cap_ho_d_hits / max(1, cap_ho_d_n), 4),
    }


def eval_board_stream_64(
    host: ReplayHost,
    manifest_path: Path,
    board_capture_dir: Path,
    step_ms: int,
    mic_gain_scale: float = 1.0,
) -> dict:
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "wake_board_test_plan", ROOT / "scripts/wake_board_test.py"
    )
    assert spec is not None and spec.loader is not None
    bt_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bt_mod)
    trials_plan = bt_mod.plan(4)

    clips_dir = manifest_path.parent
    rir = (
        read_wav_int16(board_capture_dir / "board_rir.wav").astype(np.float64) / 32768.0
    )
    rir_norm = rir / (math.sqrt(float(np.sum(rir * rir))) + 1e-12)
    noise_pool = read_wav_int16(board_capture_dir / "board_noise.wav").astype(
        np.float64
    )
    hop_n = step_ms * 16

    regimes = {
        "nominal": (-23.0, -4.0),
        "muffled": (-25.0, -9.0),
    }
    out: dict = {}
    for name, (ch_gain_db, hf_cut_db) in regimes.items():
        rng = np.random.default_rng(42)
        gain = (10.0 ** (ch_gain_db / 20.0)) * mic_gain_scale
        chunks = [noise_pool[:32000].copy()]
        spans = []
        cursor = 32000
        for t in trials_plan:
            src = read_wav_int16(clips_dir / t.file).astype(np.float64)
            conv = hf_shelf_float(np.convolve(src, rir_norm), hf_cut_db) * gain
            settle = int(1.9 * 16000)
            pause = int(0.35 * 16000)
            seg_len = len(conv) + settle + pause
            off = int(rng.integers(0, max(1, len(noise_pool))))
            bg = np.tile(np.roll(noise_pool, off), (seg_len // len(noise_pool)) + 2)[
                :seg_len
            ].copy()
            bg[: len(conv)] += conv
            chunks.append(bg)
            spans.append((t, cursor // hop_n, (cursor + len(conv) + settle) // hop_n))
            cursor += seg_len
        full = np.clip(np.concatenate(chunks), -32768, 32767).astype(np.int16)
        host.reset()
        rep = host.replay_pcm(
            [
                (True, False, full[i : i + hop_n].tolist())
                for i in range(0, len(full) - hop_n + 1, hop_n)
            ]
        )
        wake_hits = 0
        wake_scores = []
        decoy_hits = 0
        decoy_scores = []
        sleigh_scores = []
        forbidden = []
        for t, h0, h1 in spans:
            win = rep[h0:h1]
            heard = any(r[5] for r in win)
            sc = 255 if heard else max((r[4] for r in win), default=0)
            if t.kind == "wake":
                wake_hits += int(heard)
                wake_scores.append(sc)
            else:
                decoy_hits += int(heard)
                decoy_scores.append(sc)
                if t.text in ("hey sleigh", "hey slay"):
                    sleigh_scores.append(sc)
                if heard and t.text in FORBIDDEN_DECOYS:
                    forbidden.append(t.text)
        out[f"stream_{name}_wake_recall"] = round(
            wake_hits / max(1, len(wake_scores)), 4
        )
        out[f"stream_{name}_decoy_far"] = round(
            decoy_hits / max(1, len(decoy_scores)), 4
        )
        out[f"stream_{name}_min_wake"] = round(min(wake_scores, default=0) / 255.0, 4)
        out[f"stream_{name}_max_decoy"] = round(max(decoy_scores, default=0) / 255.0, 4)
        out[f"stream_{name}_sleigh_max"] = round(
            max(sleigh_scores, default=0) / 255.0, 4
        )
        out[f"stream_{name}_forbidden_hits"] = sorted(set(forbidden))
    return out


def eval_ambient_mmaps(
    host: ReplayHost,
    ambient_root: Path,
    cutoff: int,
    window: int,
    warmup: int,
    step_ms: int,
) -> dict | None:
    try:
        from mmap_ninja.ragged import RaggedMmap
    except ImportError:
        return None
    dirs = [
        ambient_root / "negative_datasets/dinner_party_eval/testing_ambient",
        ambient_root / "features/libri_clean/testing_ambient",
        ambient_root / "features/libri_other/testing_ambient",
        ambient_root / "features/audioset_eval/testing_ambient",
    ]
    existing = [d for d in dirs if d.exists()]
    if not existing:
        return None

    subsample = 2 if step_ms == 20 else 1
    total_frames = 0
    false_accepts = 0
    for d in existing:
        for mdir in sorted(d.glob("*_mmap")):
            rm = RaggedMmap(str(mdir))
            for idx in range(len(rm)):
                spec = rm[idx][::subsample]
                total_frames += len(spec)
                if np.issubdtype(spec.dtype, np.uint16):
                    q = np.clip(
                        (spec.astype(np.int32) * 256 + 333) // 666 - 128, -128, 127
                    )
                else:
                    q = np.clip(
                        np.round(spec.astype(np.float32) / (26.0 / 256.0)) - 128,
                        -128,
                        127,
                    ).astype(np.int32)
                host.reset()
                rep = host.replay_features(
                    [(True, True, False, row.tolist()) for row in q]
                )
                false_accepts += sum(1 for r in rep if r[4])
    hours = total_frames * (step_ms / 1000.0) / 3600.0
    return {
        "ambient_hours": round(hours, 2),
        "ambient_false_accepts": false_accepts,
        "ambient_faph": round(false_accepts / max(hours, 1e-9), 4),
    }


def estimate_board_cpu_pct(
    model_size: int,
    stride: int,
    step_ms: int,
    frontend_us_per_hop: float = 550.0,
) -> float:
    hops_per_s = 1000.0 / step_ms
    inferences_per_s = hops_per_s / max(1, stride)
    size_ratio = model_size / 61808.0
    est_infer_us = 3230.0 * size_ratio
    total_us_per_s = hops_per_s * frontend_us_per_hop + inferences_per_s * est_infer_us
    return round(100.0 * total_us_per_s / 1_000_000.0, 2)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Canonical multi-surface wake benchmark for parallel hillclimbing."
    )
    parser.add_argument(
        "--model", type=Path, default=ROOT / "firmware/wake/hey_slate.tflite"
    )
    parser.add_argument("--cutoff", type=int)
    parser.add_argument("--window", type=int)
    parser.add_argument("--warmup", type=int)
    parser.add_argument("--step-ms", type=int)
    parser.add_argument("--mic-gain-scale", type=float, default=1.0)
    parser.add_argument("--frontend-us", type=float, default=550.0)
    parser.add_argument(
        "--trace", type=Path, default=ROOT / ".local/sprint3/wake-feature-trace.jsonl"
    )
    parser.add_argument(
        "--board-capture", type=Path, default=ROOT / ".local/sprint3/board-capture"
    )
    parser.add_argument(
        "--clips", type=Path, default=ROOT / "tests/wake_clips/manifest.json"
    )
    parser.add_argument("--ambient-root", type=Path, default=Path("/home/blob/wake"))
    parser.add_argument("--skip-ambient", action="store_true")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()

    manifest_json = args.model.with_suffix(".json")
    meta = json.loads(manifest_json.read_text()) if manifest_json.exists() else {}
    cutoff = (
        args.cutoff
        if args.cutoff is not None
        else int(meta.get("probability_cutoff", 242))
    )
    window = (
        args.window
        if args.window is not None
        else int(meta.get("sliding_window_size", 4))
    )
    warmup = (
        args.warmup if args.warmup is not None else int(meta.get("warmup_slices", 100))
    )
    step_ms = (
        args.step_ms
        if args.step_ms is not None
        else int(meta.get("feature_step_ms", 10))
    )

    started = time.time()
    with ReplayHost() as host:
        live = eval_live_trace(
            host,
            args.trace,
            args.model,
            cutoff,
            window,
            warmup,
            step_ms,
            args.mic_gain_scale,
        )
        held = eval_heldout_and_stress(
            host, args.clips, args.board_capture, step_ms, args.mic_gain_scale
        )
        stream64 = eval_board_stream_64(
            host, args.clips, args.board_capture, step_ms, args.mic_gain_scale
        )
        ambient = (
            None
            if args.skip_ambient
            else eval_ambient_mmaps(
                host, args.ambient_root, cutoff, window, warmup, step_ms
            )
        )

    est_cpu = estimate_board_cpu_pct(
        live["model_size"],
        live["stride"],
        step_ms,
        frontend_us_per_hop=args.frontend_us,
    )
    board_domain_margin = round(
        min(
            live["live_min_wake_score"],
            stream64["stream_nominal_min_wake"],
            stream64["stream_muffled_min_wake"],
        )
        - max(
            live["live_max_decoy_score"],
            stream64["stream_nominal_max_decoy"],
            stream64["stream_muffled_max_decoy"],
        ),
        4,
    )
    composite_recall = round(
        (
            live["live_wake_recall"]
            + held["heldout24_recall"]
            + stream64["stream_nominal_wake_recall"]
            + stream64["stream_muffled_wake_recall"]
        )
        / 4.0,
        4,
    )
    ambient_ok = ambient is None or ambient["ambient_faph"] <= 0.50
    gates_pass = (
        live["arena_used"] <= BOARD_ARENA_LIMIT
        and est_cpu <= 16.0
        and live["live_wake_recall"] >= 0.958
        and live["live_decoy_far"] == 0.0
        and not live["live_forbidden_hits"]
        and held["heldout24_recall"] >= 0.958
        and held["heldout40_decoy_far"] <= 0.025
        and not held["heldout_forbidden_hits"]
        and held["talk_false_accepts"] == 0
        and held["capture16_recall"] >= 0.9375
        and held["capture8_decoy_far"] == 0.0
        and held["capture_heldout4_recall"] >= 0.75
        and held["capture_heldout3_decoy_far"] == 0.0
        and stream64["stream_nominal_wake_recall"] >= 0.958
        and stream64["stream_nominal_decoy_far"] == 0.0
        and not stream64["stream_nominal_forbidden_hits"]
        and stream64["stream_muffled_wake_recall"] >= 0.916
        and stream64["stream_muffled_decoy_far"] == 0.0
        and not stream64["stream_muffled_forbidden_hits"]
        and ambient_ok
    )

    report = {
        "model": str(args.model),
        "params": {
            "cutoff": cutoff,
            "window": window,
            "warmup": warmup,
            "step_ms": step_ms,
            "mic_gain_scale": args.mic_gain_scale,
        },
        "primary_metrics": {
            "lane1_estimated_cpu_pct": est_cpu,
            "lane2_composite_recall": composite_recall,
            "lane3_decoy_safety_margin": held["decoy_safety_margin"],
            "board_domain_margin": board_domain_margin,
            "lane4_stress96_recall": held["stress96_recall"],
            "all_gates_pass": gates_pass,
        },
        "live_trace": live,
        "board_stream_64": stream64,
        "heldout_and_stress": held,
        "ambient_18h": ambient,
        "seconds": round(time.time() - started, 2),
    }
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
