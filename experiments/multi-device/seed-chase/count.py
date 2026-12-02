import asyncio
import logging
logging.disable(logging.CRITICAL)
import test_multi_device as t
from collections import Counter
total = Counter(); cancelled_runs = []
for run in range(4):
    for seed in range(25):
        sim = asyncio.run(t.simulate(seed))
        total.update(sim.results)
        if sim.results.get("cancelled") or sim.results.get("dismissed"):
            cancelled_runs.append((run, seed, dict(sim.results), sim.violations))
print(total)
for row in cancelled_runs: print(row)
