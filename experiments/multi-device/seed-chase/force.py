import asyncio
import logging
from unittest.mock import patch
logging.disable(logging.CRITICAL)
import test_multi_device as t
from test_multi_device import A


async def scenario():
    sim = t.Simulation(1)
    original_run = sim.run

    async def run(steps):
        await sim.connect(A)
        await sim.quiet()
        await sim.turn(A, "task")
        socket = sim.sockets[A]
        for _ in range(2000):
            await asyncio.sleep(0.001)
            if any(f.get("delivery_id") and not f.get("final") for f in socket.frames):
                break
        await sim.turn(A, "chat")
        await sim.quiet()
        sim.steps = 1
        for device in t.DEVICES:
            if not sim.up(device):
                await sim.connect(device)
        await sim.quiet()
        sim.tasks.kick()
        await sim.tasks.deliver_all()
        await sim.quiet()
        for task in await sim.tasks.ledger.unspoken():
            if task.outcome is not None:
                sim.violations.append(f"{task.id} was never spoken")

    sim.run = run
    with patch.object(t, "Simulation", lambda seed: sim):
        await t.simulate(1)
    return sim

sim = asyncio.run(scenario())
print("results", sim.results, "violations", sim.violations)
