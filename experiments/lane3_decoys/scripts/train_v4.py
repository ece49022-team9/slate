import argparse
import json
import math
import os
import random
import sys
import time
import types
from pathlib import Path

os.environ["TF_CPP_MIN_LOG_LEVEL"] = "2"

import numpy as np
import tensorflow as tf
from mmap_ninja.ragged import RaggedMmap

sys.path.insert(0, "/tmp/lane3-wake/microWakeWord")
from microwakeword import mixednet, utils
from microwakeword.layers import modes

WORK = Path("/tmp/lane3-neon-76a9391d")
FEAT_ROOT = WORK / "features_v4"
FEAT_V2_ROOT = WORK / "features_v2"
FEAT_V3_ROOT = WORK / "features_v3"
NEG_ROOT = Path("/tmp/lane3-wake/datasets/negative_datasets")


class FastProvider:
    def __init__(
        self,
        name: str,
        mmap_dirs: list[Path],
        label: float,
        sampling_weight: float,
        penalty_weight: float,
        truncation: str,
        preload: bool = False,
    ):
        self.name = name
        self.label = float(label)
        self.sampling_weight = float(sampling_weight)
        self.penalty_weight = float(penalty_weight)
        self.truncation = truncation
        self.mmaps = [RaggedMmap(str(d)) for d in mmap_dirs if d.exists()]
        self.index: list[tuple[int, int]] = []
        self.cache: list[np.ndarray] | None = [] if preload else None
        for mi, rm in enumerate(self.mmaps):
            for si in range(len(rm)):
                if preload and self.cache is not None:
                    self.cache.append(np.array(rm[si], dtype=np.uint16))
                else:
                    self.index.append((mi, si))
        self.size = len(self.cache) if self.cache is not None else len(self.index)

    def sample(self, spec_len: int, rng: np.random.Generator) -> np.ndarray:
        if self.cache is not None:
            raw = self.cache[int(rng.integers(0, self.size))]
        else:
            mi, si = self.index[int(rng.integers(0, self.size))]
            raw = self.mmaps[mi][si]
        n = raw.shape[0]
        if n > spec_len:
            if self.truncation == "random":
                off = int(rng.integers(0, n - spec_len))
            else:
                off = n - spec_len
            seg = raw[off : off + spec_len]
        elif n < spec_len:
            seg = np.zeros((spec_len, 40), dtype=np.uint16)
            seg[spec_len - n :] = raw
        else:
            seg = raw
        return seg.astype(np.float32) * 0.0390625

    def all_fixed(self, spec_len: int, max_items: int = 0) -> np.ndarray:
        total = self.size if max_items <= 0 else min(self.size, max_items)
        out = np.zeros((total, spec_len, 40), dtype=np.float32)
        for i in range(total):
            if self.cache is not None:
                raw = self.cache[i]
            else:
                mi, si = self.index[i]
                raw = self.mmaps[mi][si]
            n = raw.shape[0]
            if n >= spec_len:
                seg = raw[n - spec_len :]
            else:
                seg = np.zeros((spec_len, 40), dtype=np.uint16)
                seg[spec_len - n :] = raw
            out[i] = seg.astype(np.float32) * 0.0390625
        return out


def spec_aug_batch(
    x: np.ndarray,
    rng: np.random.Generator,
    t_max: int,
    t_cnt: int,
    f_max: int,
    f_cnt: int,
    y: np.ndarray,
    protect_pos_tail: int = 30,
) -> np.ndarray:
    if t_max <= 0 and f_max <= 0:
        return x
    b, t_len, f_len = x.shape
    for i in range(b):
        if t_max > 0 and t_cnt > 0:
            hi_t = t_len - protect_pos_tail if y[i] > 0.5 else t_len
            hi_t = max(t_max + 1, hi_t)
            for _ in range(t_cnt):
                w = int(rng.integers(0, t_max + 1))
                if w > 0 and hi_t > w:
                    t0 = int(rng.integers(0, hi_t - w))
                    x[i, t0 : t0 + w, :] = 0.0
        if f_max > 0 and f_cnt > 0:
            hi_f = 26 if y[i] > 0.5 else f_len
            for _ in range(f_cnt):
                w = int(rng.integers(0, f_max + 1))
                if w > 0 and hi_f > w:
                    f0 = int(rng.integers(0, hi_f - w))
                    x[i, :, f0 : f0 + w] = 0.0
    return x


def build_providers(
    hard_penalty: float,
    pos_weight: float,
    ambient_penalty: float,
    extra_mined_dir: Path | None = None,
):
    mined_dirs = [
        FEAT_V2_ROOT / "neg_mined_ambient/training/neg_mined_ambient_mmap",
        FEAT_V3_ROOT / "neg_mined_ambient/training/neg_mined_ambient_mmap",
    ]
    if extra_mined_dir is not None and extra_mined_dir.exists():
        mined_dirs.append(extra_mined_dir)

    train_provs = [
        FastProvider(
            "pos_blob",
            [FEAT_ROOT / "pos_blob/training/pos_blob_mmap"],
            1.0,
            1.70,
            pos_weight * 1.15,
            "truncate_start",
            preload=True,
        ),
        FastProvider(
            "pos_kokoro",
            [FEAT_ROOT / "pos_kokoro/training/pos_kokoro_mmap"],
            1.0,
            1.55,
            pos_weight,
            "truncate_start",
            preload=True,
        ),
        FastProvider(
            "pos_cmd_real",
            [FEAT_ROOT / "pos_cmd_real/training/pos_cmd_real_mmap"],
            1.0,
            1.05,
            pos_weight * 1.15,
            "truncate_start",
            preload=True,
        ),
        FastProvider(
            "neg_splice_no_t",
            [FEAT_ROOT / "neg_splice_no_t/training/neg_splice_no_t_mmap"],
            0.0,
            0.80,
            0.65 * hard_penalty,
            "truncate_start",
            preload=True,
        ),
        FastProvider(
            "neg_splice_prefix",
            [FEAT_ROOT / "neg_splice_prefix/training/neg_splice_prefix_mmap"],
            0.0,
            0.95,
            1.15 * hard_penalty,
            "truncate_start",
            preload=True,
        ),
        FastProvider(
            "neg_splice_early",
            [FEAT_ROOT / "neg_splice_early/training/neg_splice_early_mmap"],
            0.0,
            0.55,
            0.70 * hard_penalty,
            "truncate_start",
            preload=True,
        ),
        FastProvider(
            "neg_blob_hard",
            [FEAT_ROOT / "neg_blob_hard/training/neg_blob_hard_mmap"],
            0.0,
            1.30,
            1.30 * hard_penalty,
            "truncate_start",
            preload=True,
        ),
        FastProvider(
            "neg_kokoro_hard",
            [FEAT_ROOT / "neg_kokoro_hard/training/neg_kokoro_hard_mmap"],
            0.0,
            1.40,
            1.20 * hard_penalty,
            "truncate_start",
            preload=True,
        ),
        FastProvider(
            "neg_talk_board",
            [FEAT_ROOT / "neg_talk_board/training/neg_talk_board_mmap"],
            0.0,
            0.40,
            ambient_penalty,
            "random",
            preload=True,
        ),
        FastProvider(
            "neg_noise_only",
            [FEAT_ROOT / "neg_noise_only/training/neg_noise_only_mmap"],
            0.0,
            0.30,
            ambient_penalty,
            "random",
            preload=True,
        ),
        FastProvider(
            "neg_coldstart",
            [FEAT_ROOT / "neg_coldstart/training/neg_coldstart_mmap"],
            0.0,
            0.95,
            2.2 * hard_penalty,
            "truncate_start",
            preload=True,
        ),
        FastProvider(
            "neg_mined_ambient",
            mined_dirs,
            0.0,
            1.15,
            1.25 * ambient_penalty,
            "truncate_start",
            preload=True,
        ),
        FastProvider(
            "dinner_party",
            sorted((NEG_ROOT / "dinner_party/training").glob("*_mmap")),
            0.0,
            1.25,
            ambient_penalty,
            "random",
            preload=False,
        ),
        FastProvider(
            "speech",
            sorted((NEG_ROOT / "speech/training").glob("*_mmap")),
            0.0,
            1.15,
            ambient_penalty,
            "random",
            preload=False,
        ),
        FastProvider(
            "no_speech",
            sorted((NEG_ROOT / "no_speech/training").glob("*_mmap")),
            0.0,
            0.70,
            0.85 * ambient_penalty,
            "random",
            preload=False,
        ),
    ]

    val_pos = [
        FastProvider(
            "val_pos_kokoro",
            [FEAT_ROOT / "pos_kokoro/validation/pos_kokoro_mmap"],
            1.0,
            1.0,
            1.0,
            "truncate_start",
            preload=True,
        ),
        FastProvider(
            "val_pos_cmd",
            [FEAT_ROOT / "pos_cmd_real/validation/pos_cmd_real_mmap"],
            1.0,
            1.0,
            1.0,
            "truncate_start",
            preload=True,
        ),
    ]
    val_negs = [
        FastProvider(
            "val_no_t",
            [FEAT_ROOT / "neg_splice_no_t/validation/neg_splice_no_t_mmap"],
            0.0,
            1.0,
            1.0,
            "truncate_start",
            preload=True,
        ),
        FastProvider(
            "val_prefix",
            [FEAT_ROOT / "neg_splice_prefix/validation/neg_splice_prefix_mmap"],
            0.0,
            1.0,
            1.0,
            "truncate_start",
            preload=True,
        ),
        FastProvider(
            "val_kokoro_hard",
            [FEAT_ROOT / "neg_kokoro_hard/validation/neg_kokoro_hard_mmap"],
            0.0,
            1.0,
            1.0,
            "truncate_start",
            preload=True,
        ),
    ]
    val_cold = FastProvider(
        "val_cold",
        [FEAT_ROOT / "neg_coldstart/training/neg_coldstart_mmap"],
        0.0,
        1.0,
        1.0,
        "truncate_start",
        preload=True,
    )
    return train_provs, val_pos, val_negs, val_cold


class RepDataAdapter:
    def __init__(self, providers: list[FastProvider], rng: np.random.Generator):
        self.providers = providers
        self.probs = np.array([p.sampling_weight for p in providers], dtype=np.float64)
        self.probs /= self.probs.sum()
        self.rng = rng

    def get_data(self, mode: str, count: int, features_length: int):
        xs = np.zeros((count, features_length, 40), dtype=np.float32)
        picks = self.rng.choice(len(self.providers), size=count, p=self.probs)
        for i, pi in enumerate(picks):
            xs[i] = self.providers[int(pi)].sample(features_length, self.rng)
        return xs, None, None


def compute_spec_len(flags, clip_duration_ms: int) -> tuple[int, int]:
    dropped = mixednet.spectrogram_slices_dropped(flags)
    s = flags.stride
    fl = 1 + int((int(16000 * clip_duration_ms / 1000) - 480) / (s * 160))
    spec_len = fl + dropped
    while spec_len % s != 0:
        fl += 1
        spec_len = fl + dropped
    return spec_len, fl


def export_tflite(
    model_weights_path: Path,
    flags,
    cfg: dict,
    providers: list[FastProvider],
    out_tflite: Path,
    seed: int,
):
    inf_model = mixednet.model(flags, shape=cfg["training_input_shape"], batch_size=1)
    inf_model.load_weights(str(model_weights_path))
    stream_dir = out_tflite.parent / f"{out_tflite.stem}_stream_saved"
    cfg_exp = dict(cfg)
    cfg_exp["train_dir"] = str(out_tflite.parent)
    utils.convert_model_saved(
        inf_model,
        cfg_exp,
        folder=stream_dir.name,
        mode=modes.Modes.STREAM_INTERNAL_STATE_INFERENCE,
    )
    adapter = RepDataAdapter(providers, np.random.default_rng(seed + 777))
    utils.convert_saved_model_to_tflite(
        cfg_exp,
        audio_processor=adapter,
        path_to_model=str(stream_dir),
        folder=str(out_tflite.parent),
        fname=out_tflite.name,
        quantize=True,
    )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--name", type=str, required=True)
    parser.add_argument("--stride", type=int, default=4)
    parser.add_argument("--first-conv-filters", type=int, default=32)
    parser.add_argument("--first-conv-kernel-size", type=int, default=5)
    parser.add_argument("--pointwise-filters", type=str, default="64,64,64,64")
    parser.add_argument("--repeat-in-block", type=str, default="1,1,1,1")
    parser.add_argument("--mixconv-kernel-sizes", type=str, default="[3,5],[7,11],[9,15],[21]")
    parser.add_argument("--residual-connection", type=str, default="0,1,1,1")
    parser.add_argument("--clip-duration-ms", type=int, default=1500)
    parser.add_argument("--hard-penalty", type=float, default=4.0)
    parser.add_argument("--pos-weight", type=float, default=2.2)
    parser.add_argument("--ambient-penalty", type=float, default=3.0)
    parser.add_argument("--steps", type=int, default=12000)
    parser.add_argument("--batch-size", type=int, default=128)
    parser.add_argument("--lr-max", type=float, default=0.0012)
    parser.add_argument("--lr-min", type=float, default=0.00003)
    parser.add_argument("--weight-decay", type=float, default=0.00015)
    parser.add_argument("--eval-every", type=int, default=1000)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--threads", type=int, default=6)
    parser.add_argument("--init-weights", type=Path, default=None)
    parser.add_argument("--extra-mined", type=Path, default=None)
    args = parser.parse_args()

    random.seed(args.seed)
    np.random.seed(args.seed)
    tf.random.set_seed(args.seed)
    tf.config.threading.set_intra_op_parallelism_threads(args.threads)
    tf.config.threading.set_inter_op_parallelism_threads(2)

    out_dir = WORK / "runs" / args.name
    out_dir.mkdir(parents=True, exist_ok=True)

    flags = types.SimpleNamespace(
        pointwise_filters=args.pointwise_filters,
        residual_connection=args.residual_connection,
        repeat_in_block=args.repeat_in_block,
        mixconv_kernel_sizes=args.mixconv_kernel_sizes,
        max_pool=0,
        first_conv_filters=args.first_conv_filters,
        first_conv_kernel_size=args.first_conv_kernel_size,
        spatial_attention=0,
        pooled=0,
        stride=args.stride,
    )
    spec_len, fl = compute_spec_len(flags, args.clip_duration_ms)
    cfg = {
        "train_dir": str(out_dir),
        "stride": args.stride,
        "window_step_ms": 10,
        "spectrogram_length": spec_len,
        "spectrogram_length_final_layer": fl,
        "clip_duration_ms": args.clip_duration_ms,
        "flags": flags.__dict__,
    }
    cfg["training_input_shape"] = modes.get_input_data_shape(cfg, modes.Modes.TRAINING)

    train_provs, val_pos_list, val_negs, val_cold = build_providers(
        args.hard_penalty, args.pos_weight, args.ambient_penalty, args.extra_mined
    )
    probs = np.array([p.sampling_weight for p in train_provs], dtype=np.float64)
    probs /= probs.sum()

    x_val_pos = np.concatenate([vp.all_fixed(spec_len) for vp in val_pos_list], axis=0)
    x_val_negs = np.concatenate([vn.all_fixed(spec_len) for vn in val_negs], axis=0)
    x_val_cold = val_cold.all_fixed(spec_len, max_items=300)
    print(
        f"RUN {args.name} spec_len={spec_len} stride={args.stride} hard_pen={args.hard_penalty} "
        f"pos_w={args.pos_weight} amb_p={args.ambient_penalty} "
        f"val_pos={len(x_val_pos)} val_neg={len(x_val_negs)}",
        flush=True,
    )

    model = mixednet.model(flags, cfg["training_input_shape"], args.batch_size)
    if args.init_weights is not None and args.init_weights.exists():
        model.load_weights(str(args.init_weights))
        print(f"Loaded init weights from {args.init_weights}", flush=True)

    optimizer = tf.keras.optimizers.AdamW(
        learning_rate=args.lr_max, weight_decay=args.weight_decay
    )

    @tf.function
    def train_step(x, y, w):
        with tf.GradientTape() as tape:
            pred = model(x, training=True)
            pred_c = tf.clip_by_value(pred, 1e-6, 1.0 - 1e-6)
            bce = -(y * tf.math.log(pred_c) + (1.0 - y) * tf.math.log(1.0 - pred_c))
            loss = tf.reduce_mean(bce * w)
        grads = tape.gradient(loss, model.trainable_variables)
        optimizer.apply_gradients(zip(grads, model.trainable_variables))
        return loss

    rng = np.random.default_rng(args.seed)
    ema_weights = [w.numpy().copy() for w in model.weights]
    ema_decay = 0.995

    best_score = -1e9
    best_path = out_dir / "best.weights.h5"
    ema_path = out_dir / "ema_last.weights.h5"
    last_path = out_dir / "last.weights.h5"
    t_start = time.time()
    loss_acc = 0.0
    loss_n = 0

    for step in range(1, args.steps + 1):
        frac = step / args.steps
        if step <= 400:
            lr = args.lr_max * (step / 400.0)
        else:
            cfrac = (step - 400) / max(1, args.steps - 400)
            lr = args.lr_min + 0.5 * (args.lr_max - args.lr_min) * (
                1.0 + math.cos(math.pi * cfrac)
            )
        optimizer.learning_rate.assign(lr)

        picks = rng.choice(len(train_provs), size=args.batch_size, p=probs)
        bx = np.empty((args.batch_size, spec_len, 40), dtype=np.float32)
        by = np.empty((args.batch_size, 1), dtype=np.float32)
        bw = np.empty((args.batch_size, 1), dtype=np.float32)
        for i, pi in enumerate(picks):
            pr = train_provs[int(pi)]
            bx[i] = pr.sample(spec_len, rng)
            by[i, 0] = pr.label
            bw[i, 0] = pr.penalty_weight

        if frac < 0.55:
            bx = spec_aug_batch(bx, rng, 3, 2, 4, 2, by[:, 0])
        elif frac < 0.80:
            bx = spec_aug_batch(bx, rng, 2, 1, 2, 1, by[:, 0])

        lv = float(train_step(tf.constant(bx), tf.constant(by), tf.constant(bw)).numpy())
        loss_acc += lv
        loss_n += 1

        if step >= 500:
            cur_w = model.weights
            for idx_w in range(len(ema_weights)):
                ema_weights[idx_w] = ema_decay * ema_weights[idx_w] + (1.0 - ema_decay) * cur_w[
                    idx_w
                ].numpy()
        else:
            ema_weights = [w.numpy().copy() for w in model.weights]

        if step % args.eval_every == 0 or step == args.steps:
            raw_backup = [w.numpy().copy() for w in model.weights]
            for w_var, w_ema in zip(model.weights, ema_weights):
                w_var.assign(w_ema)

            p_pos = model.predict(x_val_pos, batch_size=256, verbose=0).reshape(-1)
            p_neg = model.predict(x_val_negs, batch_size=256, verbose=0).reshape(-1)
            p_cold = float(np.max(model.predict(x_val_cold, batch_size=256, verbose=0)))
            pos_rec80 = float(np.mean(p_pos >= 0.80))
            pos_p10 = float(np.percentile(p_pos, 10))
            neg_p99 = float(np.percentile(p_neg, 99))
            neg_far80 = float(np.mean(p_neg >= 0.80))
            val_margin = pos_p10 - neg_p99
            score = pos_rec80 - 3.5 * neg_far80 + 0.6 * val_margin - 2.0 * p_cold

            dt = time.time() - t_start
            print(
                f"step={step:5d}/{args.steps} ({dt:5.1f}s) lr={lr:.5f} loss={loss_acc/max(1,loss_n):.4f} "
                f"v_rec80={pos_rec80:.4f} v_p10={pos_p10:.4f} v_neg99={neg_p99:.4f} "
                f"v_far80={neg_far80:.4f} cold={p_cold:.4f} sc={score:.4f}",
                flush=True,
            )
            loss_acc = 0.0
            loss_n = 0

            if step >= 4000 and score > best_score:
                best_score = score
                model.save_weights(str(best_path))

            if step == args.steps:
                model.save_weights(str(ema_path))
            for w_var, w_raw in zip(model.weights, raw_backup):
                w_var.assign(w_raw)
            if step == args.steps:
                model.save_weights(str(last_path))

    (out_dir / "config.json").write_text(
        json.dumps(
            {
                "args": vars(args)
                | {
                    "init_weights": str(args.init_weights) if args.init_weights else None,
                    "extra_mined": str(args.extra_mined) if args.extra_mined else None,
                },
                "spec_len": spec_len,
                "fl": fl,
                "best_score": best_score,
            },
            indent=2,
        )
        + "\n"
    )

    for tag, wp in (("best", best_path), ("ema_last", ema_path)):
        if wp.exists():
            out_tfl = out_dir / f"{args.name}_{tag}.tflite"
            export_tflite(wp, flags, cfg, train_provs, out_tfl, args.seed)
            print(f"Exported {out_tfl} ({out_tfl.stat().st_size} bytes)", flush=True)


if __name__ == "__main__":
    main()
