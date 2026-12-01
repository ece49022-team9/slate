import asyncio, hashlib, json, struct, sys
sys.path.insert(0, "scripts")
import check_breadboard as cb
import slate.breadboard as sb
from slate.board import BOARD, load

streams = []
original = sb.Breadboard.wires
async def wires(self, reader, writer):
    log = []
    streams.append(log)
    real = reader.readexactly
    async def readexactly(n):
        data = await real(n)
        log.append((n, data[:11].hex() if n == 11 else hashlib.sha1(data).hexdigest()[:8]))
        return data
    reader.readexactly = readexactly
    real_write = writer.write
    def write(data):
        log.append(("W", hashlib.sha1(data).hexdigest()[:8], len(data)))
        return real_write(data)
    writer.write = write
    return await original(self, reader, writer)
sb.Breadboard.wires = wires

def main(n):
    board, _ = load(BOARD.with_name("board-prototype.toml"))
    rate = board["device"]["mic"]["sample_hz"]
    out = []
    for i in range(n):
        sb.build_image()
        streams.clear()
        _, d = asyncio.run(cb.run(rate))
        s = streams[0]
        json.dump(s, open(f"/tmp/x-gate/stream-{i}.json", "w"))
        print(i, d[:12], len(s), flush=True)
main(int(sys.argv[1]))
