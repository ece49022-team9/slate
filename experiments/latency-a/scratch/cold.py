import asyncio, sys, time, json
sys.path.insert(0, "scripts")
from ledger_probe import spoken
import soxr, numpy as np
from slate.voice.client import transcribe
from slate.voice.audio import SAMPLE_RATE
import modal
from slate.stack import STT_APP

N = int(sys.argv[1]); GAP = float(sys.argv[2])
pcm16 = soxr.resample(np.frombuffer(spoken("What is seven plus five?"), dtype="<i2"), 16000, SAMPLE_RATE).astype("<i2")

async def main():
    model = modal.Cls.from_name(STT_APP, "SpeechToText")()
    for i in range(N):
        t0 = time.monotonic()
        load = await model.warm.remote.aio()
        warm_s = time.monotonic() - t0
        t1 = time.monotonic()
        text = "".join([p async for p in transcribe(pcm16.tobytes())])
        print(json.dumps({"app": STT_APP, "i": i, "warm_call_s": round(warm_s, 2), "model_load_ms": round(load), "transcribe_s": round(time.monotonic() - t1, 2), "text": text.strip()}), flush=True)
        if i < N - 1:
            await asyncio.sleep(GAP)

asyncio.run(main())
