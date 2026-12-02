import asyncio
import logging
import sys

logging.disable(logging.CRITICAL)
import test_multi_device as t

mode, runs = sys.argv[1], int(sys.argv[2])
seeds = [20] if mode == "alone" else list(range(25))
failures = 0
for run in range(runs):
    for seed in seeds:
        sim = asyncio.run(t.simulate(seed))
        if sim.violations:
            failures += 1
            print(f"run {run} seed {seed}: {sim.violations}", flush=True)
print(f"{mode}: {failures} failing simulations in {runs} runs", flush=True)
