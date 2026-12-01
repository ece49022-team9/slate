import asyncio, json, sys
import websockets
async def main(url, origin):
    async with websockets.connect(url, max_size=None) as ws:
        n=0
        async def call(method, params=None):
            nonlocal n; n+=1
            await ws.send(json.dumps({"id":n,"method":method,"params":params or {}}))
            while True:
                r=json.loads(await ws.recv())
                if r.get("id")==n: return r
        t=await call("Target.getTargets")
        ctxs={x.get("browserContextId") for x in t["result"]["targetInfos"] if origin in x.get("url","")}
        print("contexts", ctxs)
        for c in ctxs:
            params={"origin":origin,"permissions":["geolocation"]}
            if c: params["browserContextId"]=c
            print(await call("Browser.grantPermissions", params))
asyncio.run(main(sys.argv[1], sys.argv[2]))
