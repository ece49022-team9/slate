import asyncio, tempfile, time, statistics
from pathlib import Path
from slate.access.devices import Devices
from slate.tasks.store import open_store
from slate.home import Spot

async def main():
    with tempfile.TemporaryDirectory() as d:
        devices = Devices(open_store(f"file:{Path(d)/'devices.json'}"), time.time)
        ids = [await devices.register(f"{i:064x}", f"{i:012x}", f"S{i}") for i in range(50)]
        place = Spot(city="West Lafayette", region="Indiana", country="United States", latitude=40.4259, longitude=-86.9081).place()
        for i in ids[::2]:
            await devices.set_home(i, place)
        for label, target in (("linked Slate", ids[0]), ("operator Slate, borrowed home", None)):
            times = []
            for _ in range(2000):
                t = time.perf_counter_ns(); await devices.home(target); times.append(time.perf_counter_ns() - t)
            print(f"{label}: median {statistics.median(times)/1000:.1f} us, p99 {sorted(times)[1980]/1000:.1f} us over 2000 reads, 50 linked Slates")
asyncio.run(main())
