import asyncio, sys, unittest
sys.path.insert(0, "tests")
import test_code_mode as t
original = t.LocalSandbox.spawn
async def slow(self):
    if self.terminated:
        await asyncio.sleep(1.0)
    return await original(self)
t.LocalSandbox.spawn = slow
suite = unittest.TestLoader().loadTestsFromName("SandboxExecutorTests.test_runaway_program_discards_the_sandbox_and_next_run_works", t)
r = unittest.TextTestRunner(verbosity=0).run(suite)
for _, trace in r.errors + r.failures:
    print(trace.strip().splitlines()[-1][:300])
