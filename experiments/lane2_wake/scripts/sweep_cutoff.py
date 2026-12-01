import argparse
import json
import math
import sys
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, "/workspace/slate/server")
sys.path.insert(0, "/workspace/slate/scripts")

from slate.wake_replay import BOARD_ARENA_LIMIT, ReplayHost, load_trace_file, read_wav_int16
from wake_eval_suite import FORBIDDEN_DECOYS, apply_board_channel, estimate_board_cpu_pct, stretch_pcm


def sim_detector(inferred_flags, probs, armed_flags, speaking_flags, cutoff, window, warmup):
    recent = [0] * window
    idx = 0
    ignore = -warmup
    heard_list = []
    avg_list = []
    for inf, p, armed, spk in zip(inferred_flags, probs, armed_flags, speaking_flags):
        if spk:
            recent = [0] * window
            idx = 0
            guard = -min(warmup, 25)
            if ignore > guard:
                ignore = guard
            heard_list.append(False)
            avg_list.append(0)
            continue
        if not armed:
            recent = [0] * window
            idx = 0
            if ignore < 0:
                ignore += 1
            heard_list.append(False)
            avg_list.append(0)
            continue
        if inf:
            idx = (idx + 1) % window
            recent[idx] = p
        if recent[idx] < cutoff and ignore < 0:
            ignore += 1
        if ignore < 0:
            heard_list.append(False)
            avg_list.append(sum(recent) // window)
            continue
        s = sum(recent)
        if s > cutoff * window:
            heard_list.append(True)
            avg_list.append(255)
            recent = [0] * window
            idx = 0
            ignore = -warmup
        else:
            heard_list.append(False)
            avg_list.append(s // window)
    return heard_list, avg_list


def sim_clip(inferred_flags, probs, cutoff, window, warmup):
    recent = [0] * window
    idx = 0
    ignore = -warmup
    max_avg = 0
    heard_count = 0
    for inf, p in zip(inferred_flags, probs):
        if inf:
            idx = (idx + 1) % window
            recent[idx] = p
        if recent[idx] < cutoff and ignore < 0:
            ignore += 1
        if ignore < 0:
            continue
        s = sum(recent)
        if s > cutoff * window:
            heard_count += 1
            max_avg = 255
            recent = [0] * window
            idx = 0
            ignore = -warmup
        else:
            a = s // window
            if a > max_avg:
                max_avg = a
    return heard_count > 0, heard_count, max_avg


def run_pcm_raw(host: ReplayHost, pcm: np.ndarray, step_ms: int):
    hop_n = step_ms * 16
    host.reset()
    hops = [(True, False, pcm[i : i + hop_n].tolist()) for i in range(0, len(pcm) - hop_n + 1, hop_n)]
    rep = host.replay_pcm(hops)
    return [r[2] for r in rep], [r[3] for r in rep]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", type=Path, required=True)
    parser.add_argument("--step-ms", type=int, default=10)
    parser.add_argument("--warmup", type=int, default=100)
    parser.add_argument("--ambient-root", type=Path, default=Path("/home/blob/wake"))
    parser.add_argument("--with-ambient", action="store_true")
    parser.add_argument("--details", action="store_true")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()

    root = Path("/workspace/slate")
    trace_path = root / ".local/sprint3/wake-feature-trace.jsonl"
    board_capture_dir = root / ".local/sprint3/board-capture"
    manifest_path = root / "tests/wake_clips/manifest.json"

    t0 = time.time()
    session = load_trace_file(trace_path)
    ep = session.epochs[0]

    with ReplayHost() as host:
        host.set_step_ms(args.step_ms)
        info = host.load(args.model, cutoff=255, window=1, warmup=args.warmup)

        if args.step_ms == 10:
            rep_live = host.replay_features([(h.valid, True, h.speaking, h.features) for h in ep.hops])
            live_ts = [h.timestamp for h in ep.hops]
            live_inf = [r[1] for r in rep_live]
            live_prob = [r[2] for r in rep_live]
            live_armed = [True] * len(ep.hops)
            live_spk = [h.speaking for h in ep.hops]
        else:
            raw_pcm = np.array([s for h in ep.hops for s in (h.pcm or [])], dtype=np.int16)
            hop_n = args.step_ms * 16
            t_start = ep.hops[0].timestamp
            dt = args.step_ms / 1000.0
            hops = [(True, False, raw_pcm[i : i + hop_n].tolist()) for i in range(0, len(raw_pcm) - hop_n + 1, hop_n)]
            host.reset()
            rep_live = host.replay_pcm(hops)
            live_ts = [t_start + idx * dt for idx in range(len(rep_live))]
            live_inf = [r[2] for r in rep_live]
            live_prob = [r[3] for r in rep_live]
            live_armed = [True] * len(rep_live)
            live_spk = [False] * len(rep_live)

        manifest = json.loads(manifest_path.read_text())
        clips_dir = manifest_path.parent
        rir = read_wav_int16(board_capture_dir / "board_rir.wav").astype(np.float64) / 32768.0
        rir_norm = rir / (math.sqrt(float(np.sum(rir * rir))) + 1e-12)
        noise_pool = read_wav_int16(board_capture_dir / "board_noise.wav")

        rng = np.random.default_rng(20261201)
        wake_raw = []
        for item in manifest["wake"]:
            clean = read_wav_int16(clips_dir / item["file"])
            ch_pcm = apply_board_channel(clean, rir_norm, noise_pool, rng, -33.0, -46.5)
            wake_raw.append((item, *run_pcm_raw(host, ch_pcm, args.step_ms)))

        decoy_raw = []
        for item in manifest["decoys"]:
            clean = read_wav_int16(clips_dir / item["file"])
            ch_pcm = apply_board_channel(clean, rir_norm, noise_pool, rng, -31.5, -46.5)
            decoy_raw.append((item, *run_pcm_raw(host, ch_pcm, args.step_ms)))

        talk_chunks = []
        for item in manifest["talk"]:
            clean = read_wav_int16(clips_dir / item["file"])
            talk_chunks.append(apply_board_channel(clean, rir_norm, noise_pool, rng, -32.0, -46.5, lead_s=0.3, tail_s=0.3))
        talk_inf, talk_prob = run_pcm_raw(host, np.concatenate(talk_chunks), args.step_ms)

        rng_stress = np.random.default_rng(20261202)
        stress_raw = []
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
                stress_raw.append(run_pcm_raw(host, c_pcm, args.step_ms))
                stress_total += 1

        cap_wakes_raw = []
        for p in sorted(board_capture_dir.glob("wake_*.wav")):
            raw = read_wav_int16(p)
            padded = np.concatenate([np.tile(noise_pool, 2)[:24000], raw, np.tile(noise_pool, 2)[:12000]])
            cap_wakes_raw.append((p.name, *run_pcm_raw(host, padded, args.step_ms)))

        cap_decoys_raw = []
        for p in sorted(board_capture_dir.glob("decoy_*.wav")):
            raw = read_wav_int16(p)
            padded = np.concatenate([np.tile(noise_pool, 2)[:24000], raw, np.tile(noise_pool, 2)[:12000]])
            cap_decoys_raw.append((p.name, *run_pcm_raw(host, padded, args.step_ms)))

        ambient_streams = []
        ambient_hours = 0.0
        if args.with_ambient:
            from mmap_ninja.ragged import RaggedMmap

            dirs = [
                args.ambient_root / "negative_datasets/dinner_party_eval/testing_ambient",
                args.ambient_root / "features/libri_clean/testing_ambient",
                args.ambient_root / "features/libri_other/testing_ambient",
                args.ambient_root / "features/audioset_eval/testing_ambient",
            ]
            subsample = 2 if args.step_ms == 20 else 1
            total_frames = 0
            for d in dirs:
                if not d.exists():
                    continue
                for mdir in sorted(d.glob("*_mmap")):
                    rm = RaggedMmap(str(mdir))
                    for idx in range(len(rm)):
                        spec = rm[idx][::subsample]
                        total_frames += len(spec)
                        if np.issubdtype(spec.dtype, np.uint16):
                            q = np.clip((spec.astype(np.int32) * 256 + 333) // 666 - 128, -128, 127)
                        else:
                            q = np.clip(np.round(spec.astype(np.float32) / (26.0 / 256.0)) - 128, -128, 127).astype(np.int32)
                        host.reset()
                        rep = host.replay_features([(True, True, False, row.tolist()) for row in q])
                        ambient_streams.append(([r[1] for r in rep], [r[2] for r in rep]))
            ambient_hours = total_frames * (args.step_ms / 1000.0) / 3600.0

    trial_bounds = []
    for idx, t in enumerate(session.trials):
        s_t = float(t["started"])
        e_t = float(t["ended"]) + 1.5
        if idx + 1 < len(session.trials):
            e_t = min(e_t, float(session.trials[idx + 1]["started"]))
        trial_bounds.append((s_t, e_t, t))

    best_candidates = []
    for window in (3, 4, 5, 6, 7, 8):
        for cutoff in range(150, 254, 1):
            l_heard, l_avg = sim_detector(live_inf, live_prob, live_armed, live_spk, cutoff, window, args.warmup)
            w_hits, w_avgs, d_hits, d_avgs, l_forb = 0, [], 0, [], []
            for s_t, e_t, t in trial_bounds:
                win_h = False
                best_a = 0
                for ts, h, a in zip(live_ts, l_heard, l_avg):
                    if s_t <= ts <= e_t:
                        if h:
                            win_h = True
                        if a > best_a:
                            best_a = a
                if t["kind"] == "wake":
                    w_hits += int(win_h)
                    w_avgs.append(best_a)
                else:
                    d_hits += int(win_h)
                    d_avgs.append(best_a)
                    if win_h and t["text"] in FORBIDDEN_DECOYS:
                        l_forb.append(t["text"])

            live_rec = w_hits / max(1, len(w_avgs))
            live_far = d_hits / max(1, len(d_avgs))
            if live_far > 0.0 or l_forb:
                continue

            _, talk_fa, _ = sim_clip(talk_inf, talk_prob, cutoff, window, args.warmup)
            if talk_fa > 0:
                continue

            hd_hits, hd_avgs, h_forb = 0, [], []
            for item, inf, pr in decoy_raw:
                h, _, a = sim_clip(inf, pr, cutoff, window, args.warmup)
                hd_hits += int(h)
                hd_avgs.append(a)
                if h and item["text"] in FORBIDDEN_DECOYS:
                    h_forb.append(item["text"])
            hd_far = hd_hits / max(1, len(hd_avgs))
            if hd_far > 0.025 or h_forb:
                continue

            hw_hits, hw_avgs = 0, []
            for item, inf, pr in wake_raw:
                h, _, a = sim_clip(inf, pr, cutoff, window, args.warmup)
                hw_hits += int(h)
                hw_avgs.append(a)
            hw_rec = hw_hits / max(1, len(hw_avgs))

            st_hits = sum(1 for inf, pr in stress_raw if sim_clip(inf, pr, cutoff, window, args.warmup)[0])
            st_rec = st_hits / max(1, len(stress_raw))

            cw_hits = sum(1 for _, inf, pr in cap_wakes_raw if sim_clip(inf, pr, cutoff, window, args.warmup)[0])
            cd_hits = sum(1 for _, inf, pr in cap_decoys_raw if sim_clip(inf, pr, cutoff, window, args.warmup)[0])

            amb_fa = None
            amb_faph = None
            if args.with_ambient:
                amb_fa = sum(sim_clip(inf, pr, cutoff, window, args.warmup)[1] for inf, pr in ambient_streams)
                amb_faph = amb_fa / max(ambient_hours, 1e-9)

            comp = 0.5 * live_rec + 0.5 * hw_rec
            margin = (min(hw_avgs, default=0) - max(hd_avgs, default=255)) / 255.0
            amb_ok = (amb_faph is None) or (amb_faph <= 0.45)
            hard_ok = (
                live_rec >= 0.875
                and live_far == 0.0
                and hw_rec >= 0.90
                and hd_far <= 0.025
                and talk_fa == 0
                and amb_ok
            )
            best_candidates.append(
                {
                    "window": window,
                    "cutoff": cutoff,
                    "hard_ok": hard_ok,
                    "composite": round(comp, 4),
                    "live_rec": round(live_rec, 4),
                    "held_rec": round(hw_rec, 4),
                    "held_far": round(hd_far, 4),
                    "stress_rec": round(st_rec, 4),
                    "cap_rec": round(cw_hits / max(1, len(cap_wakes_raw)), 4),
                    "cap_far": round(cd_hits / max(1, len(cap_decoys_raw)), 4),
                    "margin": round(margin, 4),
                    "live_margin": round((min(w_avgs, default=0) - max(d_avgs, default=255)) / 255.0, 4),
                    "amb_fa": amb_fa,
                    "amb_faph": round(amb_faph, 4) if amb_faph is not None else None,
                }
            )

    best_candidates.sort(
        key=lambda x: (
            x["hard_ok"],
            (x["amb_faph"] is None or x["amb_faph"] <= 0.45),
            x["composite"],
            x["held_far"] == 0.0,
            x["stress_rec"],
            x["cap_rec"],
            -(x["amb_faph"] or 0.0),
            x["margin"],
        ),
        reverse=True,
    )

    est_cpu = estimate_board_cpu_pct(info["model_size"], info["stride"], args.step_ms)
    summary = {
        "model": str(args.model),
        "model_size": info["model_size"],
        "stride": info["stride"],
        "arena_used": info["arena_used"],
        "est_cpu_pct": est_cpu,
        "ambient_hours": round(ambient_hours, 2) if args.with_ambient else None,
        "seconds": round(time.time() - t0, 1),
        "top": best_candidates[:10],
    }

    if args.details and best_candidates:
        top = best_candidates[0]
        w, c = top["window"], top["cutoff"]
        missed_held = []
        for item, inf, pr in wake_raw:
            h, _, a = sim_clip(inf, pr, c, w, args.warmup)
            if not h:
                missed_held.append({"file": item["file"], "voice": item.get("voice"), "text": item.get("text"), "max_avg": a})
        hit_decoys = []
        for item, inf, pr in decoy_raw:
            h, _, a = sim_clip(inf, pr, c, w, args.warmup)
            if h or a > 120:
                hit_decoys.append({"file": item["file"], "voice": item.get("voice"), "text": item.get("text"), "heard": h, "max_avg": a})
        hit_decoys.sort(key=lambda x: x["max_avg"], reverse=True)
        summary["missed_heldout"] = missed_held
        summary["top_decoys"] = hit_decoys[:8]

    text = json.dumps(summary, indent=2)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text + "\n")
    print(text)


if __name__ == "__main__":
    main()
