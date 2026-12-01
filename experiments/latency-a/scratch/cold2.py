import asyncio, json, os, subprocess, sys, time
sys.path.insert(0, "scripts")
from ledger_probe import spoken
import soxr, numpy as np, modal
from slate.voice.client import transcribe
from slate.voice.audio import SAMPLE_RATE
from slate.stack import STT_APP

N = int(sys.argv[1])
pcm = soxr.resample(np.frombuffer(spoken("What is seven plus five?"), dtype="<i2"), 16000, SAMPLE_RATE).astype("<i2").tobytes()

def stop_mine():
    listing = json.loads(subprocess.check_output(["modal", "container", "list", "--json"]))
    ids = [c["container_id"] for c in listing if c["app_name"] == STT_APP]
    for cid in ids:
        subprocess.run(["modal", "container", "stop", cid], check=False, capture_output=True)
    return ids

async def main():
    model = modal.Cls.from_name(STT_APP, "SpeechToText")()
    for i in range(N):
        stopped = stop_mine()
        while any(c["app_name"] == STT_APP for c in json.loads(subprocess.check_output(["modal", "container", "list", "--json"]))):
            await asyncio.sleep(2)
        t0 = time.monotonic()
        load = await model.warm.remote.aio()
        cold = time.monotonic() - t0
        t1 = time.monotonic()
        text = "".join([p async for p in transcribe(pcm)])
        warm_t = time.monotonic() - t1
        print(json.dumps({"app": STT_APP, "i": i, "stopped": len(stopped), "cold_warm_call_s": round(cold, 2), "model_load_ms": round(load), "transcribe_after_s": round(warm_t, 2), "text": text.strip()}), flush=True)

asyncio.run(main())
