import asyncio, json, sys, wave, time
from pathlib import Path
from websockets.asyncio.client import connect
from slate.voice.device import device_pcm, DEVICE_RATE

async def main(wavs):
    s=json.load(open('/Users/sudarshan/Code/slate/.local/slate-homefix-exp.json'))
    url=s['url'].replace('https://','wss://')+'/api/device/socket'
    log=[]
    async with connect(url, additional_headers={'Authorization':'Bearer '+s['device_token']}, compression=None, max_size=None, open_timeout=90) as ws:
        await ws.send(json.dumps({"type":"hello","rate":DEVICE_RATE,"mcu":"esp32s3"}))
        await ws.send(json.dumps({"type":"live"}))
        audio=0
        async def reader():
            nonlocal audio
            async for m in ws:
                if isinstance(m,bytes): audio+=len(m); continue
                f=json.loads(m)
                if f.get("type")=="reply" and f.get("announcement"): continue
                log.append(f); print(json.dumps(f)[:400], flush=True)
                if f.get("type")=="live" and f.get("state")=="ended": return
        task=asyncio.create_task(reader())
        for _ in range(100):
            if any(f.get("type")=="live" and f.get("state") in ("started","ended") for f in log): break
            await asyncio.sleep(0.2)
        if any(f.get("state")=="started" for f in log):
            await asyncio.sleep(3)
            frame=DEVICE_RATE*2//50
            silence=bytes(frame)
            stream=b""
            for wav in wavs:
                stream+=device_pcm(Path(wav))+bytes(frame*1250)
            start=time.monotonic()
            for n,o in enumerate(range(0,len(stream),frame)):
                delay=start+n*0.02-time.monotonic()
                if delay>0: await asyncio.sleep(delay)
                await ws.send(stream[o:o+frame])
            await ws.send(json.dumps({"type":"hangup"}))
        try:
            async with asyncio.timeout(20): await task
        except TimeoutError: pass
        print("reply audio bytes", audio)
asyncio.run(main(sys.argv[1:]))
