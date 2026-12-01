# Workstream A: turn latency, Dec 1 2026

Scratch probes and raw run outputs behind the reports on lat/turn-latency, lat/fast-search, lat/delivery-quiet and lat/weather-check.

- scratch/probe.py: first voice probe (5 runs per turn type), superseded by scripts/profile_turns.py.
- scratch/hermes_bench.py, quality.py: direct Hermes runs comparing prompts, reasoning effort, models and search routes.
- scratch/cold.py, cold2.py: speech-to-text cold starts with and without the GPU memory snapshot.
- scratch/searchbench.py: Parallel search API latency by mode.
- runs/base.jsonl: baseline voice turns at 3f8a318. runs/after*.jsonl, final*.jsonl: lat/turn-latency. runs/search.jsonl: lat/fast-search with Hermes search. runs/weather-nokey.jsonl and weather-key.jsonl: weather with and without the search route on L's merged code.
- runs/quality.jsonl, news-*.jsonl, hb*.jsonl, mem-v4.jsonl: prompt and model comparisons against Hermes directly.
- runs/snap2.jsonl, ctl2.jsonl: cold starts with and without the snapshot.
- runs/instr-*.txt: the instruction versions compared.
- runs/applogs*.txt: Modal app logs from the experiment app around the runs.
- runs/combined.jsonl: L's merged code plus lat/fast-search, lat/delivery-quiet and feat/weather-card, five runs of every turn type (46 turns, none over 10 s). runs/final-check.jsonl: the final branch heads, approval, news and home weather.
- runs/quiet.jsonl, scratch/quiet_probe.py: live delivery-quiet probe, a background ask then 150 s of back-to-back turns, then quiet.
- scratch/brief-review*.txt: the Opus and Neon review briefs.
