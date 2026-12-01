# Lane 2 Wake Word Hillclimb Notes

## Physical Board Channel Extractor

- Built `esp_frontend_lib.c` compiled against the exact cached ESPMicroSpeechFeatures C source and verified 0 max abs diff against `ReplayHost` at both 10 ms and 20 ms step sizes.
- Convolved clean speech first with `board_rir.wav`, 35 spectral tilt and decay variants preserving the 4 to 7.5 kHz rolloff, and 24 MIT room RIRs cascaded with `board_rir.wav`.
- Scaled reverberated speech active p95 across -44.5 to -15.0 dBFS and added unconvolved real `board_noise.wav` plus AudioSet training backgrounds afterward with settled lead noise before speech start.
- Verified zero overlap between the 13 training voices in `train-blob-clips` and the 8 held-out voices in `firmware/wake/voices.json`.

## Round 1 Results at 100 Hz

- `r1_m64_s4_last`: 61,496 bytes, 23,600 byte arena, 12.70 percent estimated CPU, live recall 1.0000, heldout24 recall 1.0000, heldout40 decoy FAR 0.0000, stress96 recall 0.9688, talk false accepts 0, decoy margin +0.3529, live margin +0.7647.
- `r1_m72_s3_res_last`: 82,712 bytes, 28,400 byte arena, 17.49 percent estimated CPU, live recall 0.8750, heldout24 recall 1.0000, heldout40 decoy FAR 0.0000, stress96 recall 0.9375, decoy margin +0.3412.
- Diagnostic breakdown of the 18.78 h ambient eval set on `r1_m64_s4_last` at window 5 and cutoff 236: `dinner_party_eval` 0.75 FAPH, `audioset_eval` 2.55 FAPH, `libri_clean` 46.81 FAPH, `libri_other` 66.74 FAPH.
- Root cause: 96 percent of Round 1 positives used the board channel with a strong low-frequency spectral tilt while general speech negatives had flat spectra, letting the model rely on spectral tilt instead of pure phonetics. Clean close-mic audiobooks share natural low-frequency speech tilt and triggered that shortcut.

## Round 2 Dual-Domain Fix

- Added `clean_talk_neg` with 16,000 clean close-mic continuous speech negative streams matching clean speech band statistics, `blob_pos_clean` with 37,200 clean natural positives from the 13 training voices, and `blob_pos_board_pure` with 55,800 pure board-channel natural positives without synthetic continuation tails.
- Rebalanced sampling to a 10.1 to 1 negative-to-positive ratio with both board-channel and studio-clean positives and negatives, raised negative class weights up to 36 to 48 in stage 3, and standardized all 4 Round 2 architectures on the winning full 23-frame final depthwise kernel `[5],[7,11],[9,15],[23]`.
- Early Round 2 step 2000 to 3000 validation already showed a 100x reduction in validation ambient false positives compared to Round 1.
