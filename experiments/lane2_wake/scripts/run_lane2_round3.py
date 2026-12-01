import os
import subprocess
import sys
import time
from pathlib import Path
import yaml

ROOT = Path("/home/blob/wake")


def build_features(hard_pen: float, blob_neg_w: float, synth_boost: float):
    return [
        {"features_dir": "features_lane2_10ms/blob_pos_board_pure", "sampling_weight": 2.3, "penalty_weight": 1.0, "truth": True, "truncation_strategy": "truncate_start", "type": "mmap"},
        {"features_dir": "features_lane2_10ms/blob_pos", "sampling_weight": 0.7, "penalty_weight": 1.0, "truth": True, "truncation_strategy": "truncate_start", "type": "mmap"},
        {"features_dir": "features_lane2_10ms/blob_pos_clean", "sampling_weight": 1.0, "penalty_weight": 1.0, "truth": True, "truncation_strategy": "truncate_start", "type": "mmap"},
        {"features_dir": "features_lane2_10ms/diverse_pos", "sampling_weight": round(1.8 * synth_boost, 2), "penalty_weight": 1.0, "truth": True, "truncation_strategy": "truncate_start", "type": "mmap"},
        {"features_dir": "features_lane2_10ms/kokoro_pos", "sampling_weight": round(1.1 * synth_boost, 2), "penalty_weight": 1.0, "truth": True, "truncation_strategy": "truncate_start", "type": "mmap"},
        {"features_dir": "features_lane2_10ms/piper_pos", "sampling_weight": round(0.9 * synth_boost, 2), "penalty_weight": 1.0, "truth": True, "truncation_strategy": "truncate_start", "type": "mmap"},
        {"features_dir": "features_lane2_10ms/espeak_pos", "sampling_weight": round(0.5 * synth_boost, 2), "penalty_weight": 1.0, "truth": True, "truncation_strategy": "truncate_start", "type": "mmap"},
        {"features_dir": "features_v4/diverse_pos", "sampling_weight": 0.8, "penalty_weight": 1.0, "truth": True, "truncation_strategy": "truncate_start", "type": "mmap"},
        {"features_dir": "features/pos_k", "sampling_weight": 0.5, "penalty_weight": 1.0, "truth": True, "truncation_strategy": "truncate_start", "type": "mmap"},
        {"features_dir": "features_merged/pos_piper", "sampling_weight": 0.4, "penalty_weight": 1.0, "truth": True, "truncation_strategy": "truncate_start", "type": "mmap"},
        {"features_dir": "features_lane2_10ms/blob_neg", "sampling_weight": blob_neg_w, "penalty_weight": hard_pen, "truth": False, "truncation_strategy": "truncate_start", "type": "mmap"},
        {"features_dir": "features_lane2_10ms/diverse_neg", "sampling_weight": 5.0, "penalty_weight": round(hard_pen * 0.85, 2), "truth": False, "truncation_strategy": "truncate_start", "type": "mmap"},
        {"features_dir": "features_lane2_10ms/kokoro_neg", "sampling_weight": 3.5, "penalty_weight": round(hard_pen * 0.8, 2), "truth": False, "truncation_strategy": "truncate_start", "type": "mmap"},
        {"features_dir": "features_lane2_10ms/piper_neg", "sampling_weight": 2.5, "penalty_weight": 1.5, "truth": False, "truncation_strategy": "truncate_start", "type": "mmap"},
        {"features_dir": "features_lane2_10ms/espeak_neg", "sampling_weight": 1.2, "penalty_weight": 1.4, "truth": False, "truncation_strategy": "truncate_start", "type": "mmap"},
        {"features_dir": "features_v4/diverse_neg", "sampling_weight": 3.5, "penalty_weight": 1.5, "truth": False, "truncation_strategy": "truncate_start", "type": "mmap"},
        {"features_dir": "features/neg_k", "sampling_weight": 2.0, "penalty_weight": 1.4, "truth": False, "truncation_strategy": "truncate_start", "type": "mmap"},
        {"features_dir": "features_merged/neg_piper", "sampling_weight": 1.5, "penalty_weight": 1.3, "truth": False, "truncation_strategy": "truncate_start", "type": "mmap"},
        {"features_dir": "features_v4/espeak_neg", "sampling_weight": 1.0, "penalty_weight": 1.3, "truth": False, "truncation_strategy": "truncate_start", "type": "mmap"},
        {"features_dir": "features_lane2_10ms/board_bg_neg", "sampling_weight": 9.0, "penalty_weight": 1.5, "truth": False, "truncation_strategy": "random", "type": "mmap"},
        {"features_dir": "features_lane2_10ms/clean_talk_neg", "sampling_weight": 16.0, "penalty_weight": 1.6, "truth": False, "truncation_strategy": "random", "type": "mmap"},
        {"features_dir": "negative_datasets/speech", "sampling_weight": 24.0, "penalty_weight": 1.0, "truth": False, "truncation_strategy": "random", "type": "mmap"},
        {"features_dir": "negative_datasets/dinner_party", "sampling_weight": 20.0, "penalty_weight": 1.0, "truth": False, "truncation_strategy": "random", "type": "mmap"},
        {"features_dir": "negative_datasets/no_speech", "sampling_weight": 11.0, "penalty_weight": 1.0, "truth": False, "truncation_strategy": "random", "type": "mmap"},
        {"features_dir": "negative_datasets/dinner_party_eval", "sampling_weight": 0.0, "penalty_weight": 1.0, "truth": False, "truncation_strategy": "split", "type": "mmap"},
    ]


EXPERIMENTS = [
    {
        "name": "r3_m76_s3",
        "stride": 3,
        "first_conv_filters": 40,
        "first_conv_kernel_size": 5,
        "pointwise_filters": "76,76,76,76",
        "repeat_in_block": "1,1,1,1",
        "mixconv_kernel_sizes": "[5],[7,11],[9,15],[23]",
        "residual_connection": "0,0,0,0",
        "neg_weights": [16.0, 28.0, 42.0],
        "hard_pen": 2.3,
        "blob_neg_w": 6.5,
        "synth_boost": 1.1,
    },
    {
        "name": "r3_m84_s3",
        "stride": 3,
        "first_conv_filters": 40,
        "first_conv_kernel_size": 5,
        "pointwise_filters": "84,84,84,84",
        "repeat_in_block": "1,1,1,1",
        "mixconv_kernel_sizes": "[5],[7,11],[9,15],[23]",
        "residual_connection": "0,0,0,0",
        "neg_weights": [18.0, 32.0, 46.0],
        "hard_pen": 2.4,
        "blob_neg_w": 7.0,
        "synth_boost": 1.1,
    },
    {
        "name": "r3_m64_s3_margin",
        "stride": 3,
        "first_conv_filters": 32,
        "first_conv_kernel_size": 5,
        "pointwise_filters": "64,64,64,64",
        "repeat_in_block": "1,1,1,1",
        "mixconv_kernel_sizes": "[5],[7,11],[9,15],[23]",
        "residual_connection": "0,0,0,0",
        "neg_weights": [16.0, 28.0, 44.0],
        "hard_pen": 2.5,
        "blob_neg_w": 7.5,
        "synth_boost": 1.0,
    },
    {
        "name": "r3_m72_s3_synth",
        "stride": 3,
        "first_conv_filters": 36,
        "first_conv_kernel_size": 5,
        "pointwise_filters": "72,72,72,72",
        "repeat_in_block": "1,1,1,1",
        "mixconv_kernel_sizes": "[5],[7,11],[9,15],[23]",
        "residual_connection": "0,0,0,0",
        "neg_weights": [14.0, 24.0, 38.0],
        "hard_pen": 2.3,
        "blob_neg_w": 6.5,
        "synth_boost": 1.35,
    },
]


def main():
    os.chdir(ROOT)
    (ROOT / "logs_lane2").mkdir(exist_ok=True)
    procs = []
    for exp in EXPERIMENTS:
        name = exp["name"]
        cfg_path = ROOT / f"training_lane2_{name}.yaml"
        cfg = {
            "window_step_ms": 10,
            "train_dir": f"trained_models/lane2_{name}",
            "clip_duration_ms": 1500,
            "batch_size": 128,
            "eval_step_interval": 1000,
            "minimization_metric": None,
            "target_minimization": 0.9,
            "maximization_metric": "average_viable_recall",
            "training_steps": [12000, 10000, 8000],
            "learning_rates": [0.001, 0.0005, 0.0001],
            "positive_class_weight": [1.0, 1.0, 1.0],
            "negative_class_weight": exp["neg_weights"],
            "time_mask_max_size": [6, 3, 0],
            "time_mask_count": [2, 1, 0],
            "freq_mask_max_size": [5, 2, 0],
            "freq_mask_count": [2, 1, 0],
            "freq_mix_augmentation_prob": [0.0, 0.0, 0.0],
            "mix_up_augmentation_prob": [0.0, 0.0, 0.0],
            "features": build_features(exp["hard_pen"], exp["blob_neg_w"], exp["synth_boost"]),
        }
        cfg_path.write_text(yaml.safe_dump(cfg, sort_keys=False))

        arch_args = (
            f"--pointwise_filters '{exp['pointwise_filters']}' "
            f"--repeat_in_block '{exp['repeat_in_block']}' "
            f"--mixconv_kernel_sizes '{exp['mixconv_kernel_sizes']}' "
            f"--residual_connection '{exp['residual_connection']}' "
            f"--first_conv_filters {exp['first_conv_filters']} "
            f"--first_conv_kernel_size {exp['first_conv_kernel_size']} "
            f"--stride {exp['stride']}"
        )
        cmd = (
            f"set -euo pipefail\n"
            f"export TF_CPP_MIN_LOG_LEVEL=2 OMP_NUM_THREADS=8 TF_NUM_INTRAOP_THREADS=8 TF_NUM_INTEROP_THREADS=2\n"
            f"rm -rf trained_models/lane2_{name}\n"
            f"train/bin/python -m microwakeword.model_train_eval "
            f"--training_config={cfg_path} --train 1 --restore_checkpoint 0 "
            f"--test_tf_nonstreaming 0 --test_tflite_nonstreaming 0 "
            f"--test_tflite_nonstreaming_quantized 0 --test_tflite_streaming 0 "
            f"--test_tflite_streaming_quantized 0 "
            f"mixednet {arch_args}\n"
            f"train/bin/python scripts/convert_lane2.py --training_config {cfg_path} --weights best_weights --tag best {arch_args}\n"
            f"train/bin/python scripts/convert_lane2.py --training_config {cfg_path} --weights last_weights --tag last {arch_args}\n"
            f"echo DONE_{name}\n"
        )
        log_f = open(ROOT / f"logs_lane2/{name}.log", "w")
        p = subprocess.Popen(["bash", "-c", cmd], stdout=log_f, stderr=subprocess.STDOUT)
        procs.append((name, p, log_f))
        print(f"Started {name} pid={p.pid}", flush=True)

    t0 = time.time()
    failed = []
    for name, p, log_f in procs:
        rc = p.wait()
        log_f.close()
        print(f"Finished {name} rc={rc} elapsed={time.time() - t0:.1f}s", flush=True)
        if rc != 0:
            failed.append((name, rc))
    if failed:
        print(f"FAILED: {failed}", flush=True)
        sys.exit(1)
    print("ALL_ROUND3_DONE", flush=True)


if __name__ == "__main__":
    main()
