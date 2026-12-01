import asyncio, hashlib, json, sys
sys.path.insert(0, "scripts")
import check_breadboard as cb
from slate.board import BOARD, load
from slate.breadboard import breadboard, build_image

captured = []
orig = cb.breadboard
from contextlib import asynccontextmanager
@asynccontextmanager
async def spy(**kw):
    async with orig(**kw) as bench:
        yield bench
        captured.append({"lines": list(bench.link.lines), "frames": [(f.ns, hashlib.sha256(f.data).hexdigest()[:12]) for f in bench.oled.frames]})
cb.breadboard = spy

def main(n):
    build_image()
    board, _ = load(BOARD.with_name("board-prototype.toml"))
    rate = board["device"]["mic"]["sample_hz"]
    digests = []
    for i in range(n):
        _, d = asyncio.run(cb.run(rate))
        digests.append(d[:12])
        print(i, d[:12], flush=True)
    json.dump({"digests": digests, "runs": captured}, open("/tmp/x-gate/det.json", "w"))
main(int(sys.argv[1]))
