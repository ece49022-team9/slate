# K2 Hey Slate Wake Word Notes and Backup

## Root Causes Verified on Hardware
- Removed untrained 0.70 pre-emphasis filter and 12 dB EnergyGate skips in firmware/main/wake.cpp.
- Verified 0-LSB bit-for-bit TFLite Micro replay on 6,931 live hardware hops and 1,732 inferences in wake-feature-trace.jsonl, with 99.96 percent exact C frontend parity.
- Moved model copy, variables, and 40,960-byte tensor arena into 8 MB PSRAM at 9388fdd so internal SRAM free stays near 76 KB, clearing the 32 KB eduroam and TLS floor.
- Pinned disjoint 21-voice split in firmware/wake/voices.json: 8 held-out evaluation voices and 13 training voices.

## Parallel Neon Hillclimbing Checkpoints Backed Up Here
- Lane 2 Round 1 r1_m64_s4_last hit 1.000 live recall, 1.000 heldout24 recall, 0.000 decoy FAR, and 0.9688 stress96 recall; Round 2 dual-domain training is running to eliminate clean-speech spectral tilt false accepts on LibriSpeech.
- Lane 3 Wave 1 exp1_s3_res_p4 hit 1.000 live recall, +0.9843 live margin, and 0.000 decoy FAR; Wave 2 adds cold-start zero negatives and vowel-only splice_no_t decoys.
- Lane 4 committed pre-frontend wake PCM gain scaling at 10d74b2 and is sweeping multi-condition models.
