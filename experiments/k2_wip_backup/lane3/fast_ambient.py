import argparse
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np
from mmap_ninja.ragged import RaggedMmap

sys.path.insert(0, "/workspace/slate/server")
from slate.wake_replay import ReplayHost


def _eval_chunk(args):
    model_path, cutoff, window, warmup, step_ms, q_rows = args
    with ReplayHost() as host:
        host.set_step_ms(step_ms)
        host.load(Path(model_path), cutoff=cutoff, window=window, warmup=warmup)
        rep = host.replay_features([(True, True, False, row.tolist()) for row in q_rows])
        fa = sum(1 for r in rep if r[4])
        max_avg = max((255 if r[4] else r[3] for r in rep), default=0)
        return len(q_rows), fa, max_avg


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", type=Path, required=True)
    parser.add_argument("--cutoff", type=int, required=True)
    parser.add_argument("--window", type=int, required=True)
    parser.add_argument("--warmup", type=int, default=100)
    parser.add_argument("--step-ms", type=int, default=10)
    parser.add_argument(
        "--ambient-dir",
        type=Path,
        default=Path("/tmp/lane3-wake/datasets/negative_datasets/dinner_party_eval/testing_ambient"),
    )
    args = parser.parse_args()

    t0 = time.time()
    jobs = []
    for mdir in sorted(args.ambient_dir.glob("*_mmap")):
        rm = RaggedMmap(str(mdir))
        for idx in range(len(rm)):
            spec = rm[idx]
            if np.issubdtype(spec.dtype, np.uint16):
                q = np.clip((spec.astype(np.int32) * 256 + 333) // 666 - 128, -128, 127).astype(
                    np.int8
                )
            else:
                q = np.clip(
                    np.round(spec.astype(np.float32) / (26.0 / 256.0)) - 128, -128, 127
                ).astype(np.int8)
            chunk_size = 120000
            for s in range(0, len(q), chunk_size):
                jobs.append(
                    (
                        str(args.model),
                        args.cutoff,
                        args.window,
                        args.warmup,
                        args.step_ms,
                        q[s : s + chunk_size],
                    )
                )

    total_frames = 0
    total_fa = 0
    max_avg = 0
    with ProcessPoolExecutor(max_workers=min(16, len(jobs))) as pool:
        for nf, fa, ma in pool.map(_eval_chunk, jobs):
            total_frames += nf
            total_fa += fa
            if ma > max_avg:
                max_avg = ma

    hours = total_frames * (args.step_ms / 1000.0) / 3600.0
    print(
        f"AMBIENT {args.model.name} c={args.cutoff} w={args.window}: "
        f"hours={hours:.2f} fa={total_fa} faph={total_fa/max(hours,1e-9):.4f} "
        f"max_avg={max_avg} ({time.time()-t0:.1f}s)"
    )


if __name__ == "__main__":
    main()
