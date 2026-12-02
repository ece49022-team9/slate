import asyncio
import logging
import sys

logging.disable(logging.CRITICAL)
import test_multi_device as t


async def one(seed):
    sim = await t.simulate(seed)
    if not sim.violations:
        return None
    lines = [f"seed {seed}: {sim.violations} results={sim.results}"]
    for task in await sim.tasks.ledger.tasks():
        if task.spoken_at is None:
            lines.append(f"  {task.id} state={task.state} attempts={task.delivery_attempts} owner={sim.homes.get(task.id)} history={[(e.event, e.detail) for e in task.history]}")
    return "\n".join(lines)

runs = int(sys.argv[1])
found = 0
for run in range(runs):
    for seed in range(25):
        report = asyncio.run(one(seed))
        if report:
            found += 1
            print(f"run {run} {report}", flush=True)
print("failures", found, flush=True)
