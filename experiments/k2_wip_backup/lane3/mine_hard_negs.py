import argparse
import os
import shutil
import sys
import time
from pathlib import Path

os.environ["TF_CPP_MIN_LOG_LEVEL"] = "2"

import numpy as np
import tensorflow as tf
from mmap_ninja.ragged import RaggedMmap

sys.path.insert(0, "/tmp/lane3-wake/microWakeWord")
from microwakeword import mixednet
from microwakeword.layers import modes
import json

WORK = Path("/tmp/lane3-neon-76a9391d")
FEAT_ROOT = WORK / "features"
NEG_ROOT = Path("/tmp/lane3-wake/datasets/negative_datasets")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--run-dir", type=Path, required=True)
    parser.add_argument("--weights", type=str, default="best.weights.h5")
    parser.add_argument("--out-mmap", type=Path, required=True)
    parser.add_argument("--thresh", type=float, default=0.05)
    parser.add_argument("--max-per-source", type=int, default=4000)
    args = parser.parse_args()

    cfg_json = json.loads((args.run_dir / "config.json").read_text())
    rargs = cfg_json["args"]
    spec_len = int(cfg_json["spec_len"])
    fl = int(cfg_json["fl"])

    import types

    flags = types.SimpleNamespace(
        pointwise_filters=rargs["pointwise_filters"],
        residual_connection=rargs["residual_connection"],
        repeat_in_block=rargs["repeat_in_block"],
        mixconv_kernel_sizes=rargs["mixconv_kernel_sizes"],
        max_pool=0,
        first_conv_filters=rargs["first_conv_filters"],
        first_conv_kernel_size=rargs["first_conv_kernel_size"],
        spatial_attention=0,
        pooled=0,
        stride=rargs["stride"],
    )
    cfg = {
        "stride": rargs["stride"],
        "window_step_ms": 10,
        "spectrogram_length": spec_len,
        "spectrogram_length_final_layer": fl,
        "flags": flags.__dict__,
    }
    inp_shape = modes.get_input_data_shape(cfg, modes.Modes.TRAINING)
    model = mixednet.model(flags, inp_shape, 256)
    model.load_weights(str(args.run_dir / args.weights))

    sources = [
        ("neg_splice_no_t", FEAT_ROOT / "neg_splice_no_t/training/neg_splice_no_t_mmap", "truncate_start", 12000),
        ("neg_splice_prefix", FEAT_ROOT / "neg_splice_prefix/training/neg_splice_prefix_mmap", "truncate_start", 10000),
        ("neg_blob_hard", FEAT_ROOT / "neg_blob_hard/training/neg_blob_hard_mmap", "truncate_start", 9000),
        ("neg_kokoro_hard", FEAT_ROOT / "neg_kokoro_hard/training/neg_kokoro_hard_mmap", "truncate_start", 16000),
        ("neg_talk_board", FEAT_ROOT / "neg_talk_board/training/neg_talk_board_mmap", "random", 2200),
    ]
    for dp in sorted((NEG_ROOT / "dinner_party/training").glob("*_mmap")):
        sources.append((dp.name, dp, "random", 15000))
    for sp in sorted((NEG_ROOT / "speech/training").glob("*_mmap")):
        sources.append((sp.name, sp, "random", 15000))

    rng = np.random.default_rng(777)
    mined_specs: list[np.ndarray] = []
    t0 = time.time()

    for name, mpath, mode, limit in sources:
        if not mpath.exists():
            continue
        rm = RaggedMmap(str(mpath))
        total = len(rm)
        idxs = np.arange(total)
        if total > limit:
            idxs = rng.choice(total, size=limit, replace=False)

        scored: list[tuple[float, np.ndarray]] = []
        bs = 256
        for start in range(0, len(idxs), bs):
            chunk = idxs[start : start + bs]
            batch_u16 = []
            bx = np.zeros((len(chunk), spec_len, 40), dtype=np.float32)
            for bi, idx in enumerate(chunk):
                raw = np.array(rm[int(idx)], dtype=np.uint16)
                n = raw.shape[0]
                if n > spec_len:
                    off = int(rng.integers(0, n - spec_len)) if mode == "random" else (n - spec_len)
                    seg = raw[off : off + spec_len]
                elif n < spec_len:
                    seg = np.zeros((spec_len, 40), dtype=np.uint16)
                    seg[spec_len - n :] = raw
                else:
                    seg = raw
                batch_u16.append(seg)
                bx[bi] = seg.astype(np.float32) * 0.0390625
            preds = model(bx, training=False).numpy().reshape(-1)
            for bi, p in enumerate(preds):
                if float(p) >= args.thresh:
                    scored.append((float(p), batch_u16[bi]))

        scored.sort(key=lambda x: -x[0])
        kept = scored[: args.max_per_source]
        mined_specs.extend(x[1] for x in kept)
        top_p = kept[0][0] if kept else 0.0
        print(f"mined {name:30s}: scanned={len(idxs):5d} hits={len(scored):5d} kept={len(kept):4d} top={top_p:.4f}", flush=True)

    if args.out_mmap.exists():
        shutil.rmtree(args.out_mmap)
    args.out_mmap.parent.mkdir(parents=True, exist_ok=True)
    if mined_specs:
        RaggedMmap.from_lists(str(args.out_mmap), mined_specs)
    print(f"TOTAL MINED: {len(mined_specs)} in {time.time()-t0:.1f}s -> {args.out_mmap}", flush=True)


if __name__ == "__main__":
    main()
