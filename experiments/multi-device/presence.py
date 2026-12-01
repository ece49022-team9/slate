import asyncio
import json
import sys
import time
from pathlib import Path

import httpx
import websockets

config = json.loads(Path(sys.argv[1]).read_text())
seconds = float(sys.argv[2])
logs = Path(sys.argv[3])
logs.mkdir(parents=True, exist_ok=True)
url = config["url"]
socket_url = "wss://" + url.removeprefix("https://") + "/api/device/socket"
started = time.time()


def stamp() -> str:
    return time.strftime("%H:%M:%S", time.localtime()) + f".{int(time.time() * 1000) % 1000:03d}"


async def device(name: str, entry: dict, stats: dict) -> None:
    log = (logs / f"client-{name}.log").open("w")

    def note(line: str) -> None:
        log.write(f"{stamp()} {line}\n")
        log.flush()

    note(f"device {name} id {entry['device_id']} linked by {entry['how']}")
    while time.time() - started < seconds:
        try:
            async with websockets.connect(
                socket_url,
                additional_headers={"Authorization": f"Bearer {entry['token']}"},
                compression=None,
                max_size=None,
                open_timeout=30,
            ) as socket:
                stats["connects"] += 1
                note(f"connected (connect #{stats['connects']})")
                await socket.send(
                    json.dumps({"type": "hello", "rate": 16000, "codec": "pcm", "mcu": f"probe-{name}"})
                )
                while time.time() - started < seconds:
                    try:
                        message = await asyncio.wait_for(socket.recv(), timeout=5)
                    except TimeoutError:
                        continue
                    if isinstance(message, bytes):
                        continue
                    note(f"frame {message[:200]}")
                note("probe window over; closing normally")
                await socket.close()
                return
        except websockets.ConnectionClosed as closed:
            stats["closes"].append([stamp(), closed.rcvd.code if closed.rcvd else None, closed.rcvd.reason if closed.rcvd else None])
            note(f"closed by server: code {closed.rcvd.code if closed.rcvd else None} reason {closed.rcvd.reason if closed.rcvd else None!r}")
        except Exception as error:
            stats["errors"].append([stamp(), repr(error)])
            note(f"error {error!r}")
        await asyncio.sleep(1)


async def watch(stats: dict) -> None:
    log = (logs / "owner-online.log").open("w")
    async with httpx.AsyncClient(base_url=url, cookies={"slate_owner": config["owner_cookie"]}, timeout=30) as client:
        while time.time() - started < seconds:
            listed = (await client.get("/api/devices")).json()
            row = {d["name"]: d["online"] for d in listed}
            stats["samples"].append(row)
            log.write(f"{stamp()} {json.dumps(row)}\n")
            log.flush()
            await asyncio.sleep(5)


async def main() -> None:
    stats = {name: {"connects": 0, "closes": [], "errors": []} for name in config["devices"]}
    owner = {"samples": []}
    await asyncio.gather(
        *(device(name, entry, stats[name]) for name, entry in config["devices"].items()),
        watch(owner),
    )
    both = sum(1 for row in owner["samples"] if row and all(row.values()))
    summary = {
        "seconds": seconds,
        "devices": stats,
        "owner_samples": len(owner["samples"]),
        "samples_with_every_device_online": both,
    }
    (logs / "summary.json").write_text(json.dumps(summary, indent=2))
    print(json.dumps(summary, indent=2))


asyncio.run(main())
