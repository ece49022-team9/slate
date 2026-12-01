import asyncio, json, sys
from websockets.asyncio.client import connect
async def main():
    s=json.load(open('/Users/sudarshan/Code/slate/.local/slate-homefix-exp.json'))
    url=s['url'].replace('https://','wss://')+'/api/device/socket'
    async with connect(url, additional_headers={'Authorization':'Bearer '+s['device_token']}, compression=None, max_size=None, open_timeout=90) as ws:
        await ws.send(json.dumps({"type":"hello","rate":16000,"mcu":"esp32s3"}))
        frames=[]
        try:
            async with asyncio.timeout(15):
                async for m in ws:
                    frames.append(json.loads(m) if isinstance(m,str) else len(m))
        except TimeoutError: pass
        print(json.dumps(frames), ws.close_code, ws.close_reason)
asyncio.run(main())
