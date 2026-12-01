# K2 Wake Word Board Run 4 Root Cause and Run 5 Calibration Plan

## 1. Board Run 4 Outcomes at 02d115a
- Passed 5 of 7 gates:
  - Decoys rejected: 0 of 40 accepted, Eric hey sleigh 0.69, Jessica hey sleigh 0.00, 36 of 40 decoys 0.00.
  - Continuous talk: 0 false accepts across 50 seconds.
  - Mute: 0 detections while muted.
  - Screen and Wi-Fi A/B: wake-on idle median 17.5 ms vs wake-off 12.8 ms, p95 20.7 ms below 30.3 ms 33 Hz budget, 0 post-boot link faults, 80,576 B minimum internal SRAM free above 32,768 B floor.
- Failed 2 in-scope gates:
  - Wake CPU peak: 24.28 percent during Jessica's 6.3 s live turn vs 20.0 percent ceiling. All 26 idle and talk windows sat at 15.71 to 16.87 percent.
  - Wake recall: 19 of 24 at 0.792 vs Run 3 24 of 24 at 1.000. Missed Sarah delivery wake_22 at 0.84, Alice plain wake_00 at 0.83, Jessica plain wake_15 at 0.74, Daniel plain wake_09 at 0.70, and Eric command wake_14 at 0.53.

## 2. Exact Root Causes Proven Offline
1. Turn-time CPU contention and stride 3 cost:
   - Stride 3 runs 33.3 inferences per second vs 25.0 at stride 4, raising steady CPU from 13.34 percent to 16.23 percent.
   - During SLATE_LISTEN and SLATE_TRANSCRIBE, wake.cpp kept calling interpreter->Invoke even though armed was false, contending with Core 1 Opus encoding and pushing infer_us from 3.2 ms to 4.8 ms and CPU to 24.28 percent.
   - Commit 3beb896 skips Invoke whenever armed is false while keeping FrontendProcessSamples warm when not speaking, dropping turn CPU to ~5.2 percent and returning steady CPU to ~13.4 percent at stride 4.
2. Offline-to-board score gap and muffled-treble shortcut:
   - Physical sweep deconvolution in board-capture/summary.json shows the Slate PDM mic channel has -7.4 dB at 4-6 kHz and -13.5 dB at 6-7.5 kHz, plus directional laptop treble roll-off.
   - Previously scripts/wake_eval_suite.py normalized every clip to -33.0 dBFS and reset before every clip, hiding the 11 dB natural voice level spread measured in wake-feature-trace.jsonl from -37.3 dBFS to -26.5 dBFS and hiding continuous PCAN state.
   - Model r2_m64_s3_last used negative_class_weight up to 36.0 with clean hey sleigh negatives and window=7, teaching a brittle shortcut that penalized muffled 4-7.5 kHz /t/ bursts: capture16_recall on real PDM board recordings dropped from 0.75 in Run 3 to 0.25 in Run 4, and Jessica wake_15 collapsed from 1.00 to 0.18 under -10 dB treble shelf.

## 3. Run 5 Parallel Hill-Climbing Architecture
- Upgraded scripts/wake_eval_suite.py in 12c08f1 with continuous un-reset 64-trial streams at fixed speaker gain -23 dB and off-axis HF-muffled -9 dB above 3.2 kHz, plus real PDM board-capture recall and decoy gates.
- Neon Lane 2 on slate-wake-train-7d0b: retraining and warm-starting stride-4 MixedNet models with 12 non-held-out real PDM board positives, 5 non-held-out real PDM decoys, matched HF-muffled positives and hey sleigh negatives so 300-3200 Hz vowel clipping and stop-closure valley drive classification, moderate negative_class_weight, and 18.82h ambient verification.
- Neon Lane 3 on k2-lane3-decoys-b9647e9a: surgical unreleased/glottalized/HF-muffled phonetic closure splice training at stride 4 plus 2D cutoff and window calibration in 3..5 to maximize board-domain margin.
