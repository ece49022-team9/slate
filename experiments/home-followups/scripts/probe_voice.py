import asyncio, json, sys, time
from pathlib import Path
from slate.voice.device import simulate

async def main(label, out, names):
    rows = []
    for name in names:
        started = time.monotonic()
        try:
            result = await simulate(Path(f"/tmp/homefix/wav/{name}.wav"))
            row = {"case": name, "transcript": result.transcript, "reply": result.reply,
                   "wall_s": round(time.monotonic() - started, 2),
                   "timings": result.timings}
        except Exception as error:
            row = {"case": name, "error": repr(error), "wall_s": round(time.monotonic() - started, 2)}
        print(json.dumps({k: v for k, v in row.items() if k != "timings"}), flush=True)
        rows.append(row)
    with open(out, "a") as f:
        for row in rows:
            f.write(json.dumps({"label": label, **row}) + "\n")

asyncio.run(main(sys.argv[1], sys.argv[2], sys.argv[3:]))
