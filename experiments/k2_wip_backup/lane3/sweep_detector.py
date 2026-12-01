import argparse
import json
import math
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, "/workspace/slate/server")
sys.path.insert(0, "/workspace/slate/scripts")

from slate.wake import WakeDetector, WakeSettings
from slate.wake_replay import ReplayHost, load_trace_file, read_wav_int16
from wake_eval_suite import FORBIDDEN_DECOYS, apply_board_channel, stretch_pcm

ROOT = Path("/workspace/slate")


def eval_stream_probs(
    probs: list[tuple[bool, int]], cutoff: int, window: int, warmup: int
) -> tuple[bool, int]:
    det = WakeDetector(WakeSettings(cutoff=cutoff, window=window, warmup=warmup))
    heard = False
    best_avg = 0
    for inf, p in probs:
        h = det.step(inf, p)
        if h:
            heard = True
        a = 255 if h else det.average()
        if a > best_avg:
            best_avg = a
    return heard, best_avg


def eval_stream_count(
    probs: list[tuple[bool, int]], cutoff: int, window: int, warmup: int
) -> int:
    det = WakeDetector(WakeSettings(cutoff=cutoff, window=window, warmup=warmup))
    cnt = 0
    for inf, p in probs:
        if det.step(inf, p):
            cnt += 1
    return cnt


def collect_raw_probs(model_path: Path, step_ms: int = 10):
    manifest_path = ROOT / "tests/wake_clips/manifest.json"
    manifest = json.loads(manifest_path.read_text())
    clips_dir = manifest_path.parent
    bdir = ROOT / ".local/sprint3/board-capture"
    rir = read_wav_int16(bdir / "board_rir.wav").astype(np.float64) / 32768.0
    rir_norm = rir / (math.sqrt(float(np.sum(rir * rir))) + 1e-12)
    noise_pool = read_wav_int16(bdir / "board_noise.wav")

    session = load_trace_file(ROOT / ".local/sprint3/wake-feature-trace.jsonl")
    ep = session.epochs[0]

    with ReplayHost() as host:
        host.set_step_ms(step_ms)
        info = host.load(model_path, cutoff=254, window=4, warmup=100)

        live_rep = host.replay_features(
            [(h.valid, True, h.speaking, h.features) for h in ep.hops]
        )
        live_hops = [
            (h.timestamp, h.valid, h.speaking, r[1], r[2])
            for h, r in zip(ep.hops, live_rep, strict=True)
        ]

        rng = np.random.default_rng(20261201)
        hop_n = step_ms * 16

        def run_pcm(pcm):
            host.reset()
            hops = [
                (True, False, pcm[i : i + hop_n].tolist())
                for i in range(0, len(pcm) - hop_n + 1, hop_n)
            ]
            rep = host.replay_pcm(hops)
            return [(r[2], r[3]) for r in rep if r[0]]

        held_wakes = []
        for item in manifest["wake"]:
            clean = read_wav_int16(clips_dir / item["file"])
            ch = apply_board_channel(clean, rir_norm, noise_pool, rng, -33.0, -46.5)
            held_wakes.append((item, run_pcm(ch)))

        held_decoys = []
        for item in manifest["decoys"]:
            clean = read_wav_int16(clips_dir / item["file"])
            ch = apply_board_channel(clean, rir_norm, noise_pool, rng, -31.5, -46.5)
            held_decoys.append((item, run_pcm(ch)))

        talk_chunks = []
        for item in manifest["talk"]:
            clean = read_wav_int16(clips_dir / item["file"])
            talk_chunks.append(
                apply_board_channel(
                    clean, rir_norm, noise_pool, rng, -32.0, -46.5, lead_s=0.3, tail_s=0.3
                )
            )
        talk_probs = run_pcm(np.concatenate(talk_chunks))

        rng_s = np.random.default_rng(20261202)
        stress_probs = []
        s_idx = 0
        for item in manifest["wake"]:
            clean = read_wav_int16(clips_dir / item["file"])
            conds = [
                apply_board_channel(clean, rir_norm, noise_pool, rng_s, -41.5, -49.5),
                apply_board_channel(clean, rir_norm, noise_pool, rng_s, -23.0, -46.0),
                apply_board_channel(clean, rir_norm, noise_pool, rng_s, -32.5, -39.5),
                apply_board_channel(
                    stretch_pcm(clean, 0.88 if s_idx % 2 == 0 else 1.14),
                    rir_norm,
                    noise_pool,
                    rng_s,
                    -33.5,
                    -46.5,
                ),
            ]
            for c_pcm in conds:
                stress_probs.append(run_pcm(c_pcm))
                s_idx += 1

    return info, session.trials, live_hops, held_wakes, held_decoys, talk_probs, stress_probs


def eval_live(trials, live_hops, cutoff: int, window: int, warmup: int):
    det = WakeDetector(WakeSettings(cutoff=cutoff, window=window, warmup=warmup))
    timed = []
    for ts, valid, speaking, inf, p in live_hops:
        if speaking:
            det.disarm(True)
            timed.append((ts, 0, False))
            continue
        if not valid:
            timed.append((ts, 0, False))
            continue
        h = det.step(inf, p)
        a = 255 if h else det.average()
        timed.append((ts, a, h))
    w_hits = 0
    w_avgs = []
    d_hits = 0
    d_avgs = []
    for idx, t in enumerate(trials):
        s_t = float(t["started"])
        e_t = float(t["ended"]) + 1.5
        if idx + 1 < len(trials):
            e_t = min(e_t, float(trials[idx + 1]["started"]))
        win = [r for r in timed if s_t <= r[0] <= e_t]
        heard = any(r[2] for r in win)
        best = max((r[1] for r in win), default=0)
        if t["kind"] == "wake":
            w_hits += int(heard)
            w_avgs.append(best)
        else:
            d_hits += int(heard)
            d_avgs.append(best)
    return (
        w_hits / max(1, len(w_avgs)),
        d_hits / max(1, len(d_avgs)),
        (min(w_avgs, default=0) - max(d_avgs, default=255)) / 255.0,
        min(w_avgs, default=0) / 255.0,
        max(d_avgs, default=0) / 255.0,
    )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", type=Path, required=True)
    parser.add_argument("--warmup", type=int, default=100)
    args = parser.parse_args()

    info, trials, live_hops, held_wakes, held_decoys, talk_probs, stress_probs = collect_raw_probs(
        args.model
    )
    print(f"MODEL {args.model.name} info={info}")

    best_row = None
    rows = []
    for window in (3, 4, 5, 6, 7):
        for cutoff in range(100, 254, 4):
            w_res = [eval_stream_probs(p, cutoff, window, args.warmup) for _, p in held_wakes]
            d_res = [eval_stream_probs(p, cutoff, window, args.warmup) for _, p in held_decoys]
            h_rec = sum(1 for h, _ in w_res if h) / len(w_res)
            h_far = sum(1 for h, _ in d_res if h) / len(d_res)
            h_min_w = min(a for _, a in w_res) / 255.0
            h_max_d = max(a for _, a in d_res) / 255.0
            margin = h_min_w - h_max_d
            talk_fa = eval_stream_count(talk_probs, cutoff, window, args.warmup)
            l_rec, l_far, l_mar, l_min_w, l_max_d = eval_live(
                trials, live_hops, cutoff, window, args.warmup
            )
            ok = (
                h_far == 0.0
                and l_far == 0.0
                and talk_fa == 0
                and h_rec >= 0.875
                and l_rec >= 0.875
            )
            s_rec = sum(
                1 for p in stress_probs if eval_stream_probs(p, cutoff, window, args.warmup)[0]
            ) / len(stress_probs)
            row = {
                "ok": ok,
                "window": window,
                "cutoff": cutoff,
                "margin": round(margin, 4),
                "h_rec": round(h_rec, 4),
                "h_far": round(h_far, 4),
                "h_min_w": round(h_min_w, 4),
                "h_max_d": round(h_max_d, 4),
                "l_rec": round(l_rec, 4),
                "l_far": round(l_far, 4),
                "l_mar": round(l_mar, 4),
                "talk_fa": talk_fa,
                "stress96": round(s_rec, 4),
            }
            rows.append(row)
            key = (ok, margin, l_mar, s_rec, cutoff)
            if best_row is None or key > best_row[0]:
                best_row = (key, row)

    top = sorted(
        rows, key=lambda r: (r["ok"], r["margin"], r["l_mar"], r["stress96"]), reverse=True
    )[:10]
    print("TOP_SETTINGS:")
    for r in top:
        print(" ", json.dumps(r))

    best = best_row[1]
    cw, cc = best["window"], best["cutoff"]
    print(f"DIAGNOSTICS at window={cw} cutoff={cc}:")
    w_diag = []
    for item, p in held_wakes:
        h, a = eval_stream_probs(p, cc, cw, args.warmup)
        w_diag.append((a, h, item["file"], item["voice"], item["variant"]))
    for a, h, fn, v, var in sorted(w_diag)[:8]:
        print(f"  LOW_WAKE avg={a:3d} heard={str(h):5s} {fn} {v:8s} {var}")
    d_diag = []
    for item, p in held_decoys:
        h, a = eval_stream_probs(p, cc, cw, args.warmup)
        d_diag.append((a, h, item["file"], item["voice"], item["text"]))
    for a, h, fn, v, txt in sorted(d_diag, reverse=True)[:10]:
        print(f"  TOP_DECOY avg={a:3d} heard={str(h):5s} {fn} {v:8s} {txt}")


if __name__ == "__main__":
    main()
