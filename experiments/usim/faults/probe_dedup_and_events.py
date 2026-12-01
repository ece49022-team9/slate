import asyncio
import json
import os
import struct
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path

from slate.breadboard import breadboard, tone
from websockets.asyncio.server import serve

OUT = Path("experiments/usim/faults/logs/dedup_and_events.json")
TOKEN = "slate-usim-faults-dedup"
REPLY_TONE = tone(880, 7000, 0.25, 16000)


@contextmanager
def provision(url: str):
    keys = {"SLATE_CLOUD_URL": url, "SLATE_DEVICE_TOKEN": TOKEN}
    prev = {k: os.environ.get(k) for k in keys}
    os.environ.update(keys)
    try:
        yield
    finally:
        for k, v in prev.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def audible_samples(pcm: bytes) -> int:
    n = len(pcm) // 2
    if n == 0:
        return 0
    return sum(1 for s in struct.unpack(f"<{n}h", pcm[: n * 2]) if abs(s) > 20)


async def recv_kind(sock, kind: str, timeout: float = 20):
    async with asyncio.timeout(timeout):
        while True:
            frame = await sock.recv()
            if isinstance(frame, str):
                doc = json.loads(frame)
                if doc.get("type") == kind:
                    return doc


async def test_dedup() -> dict:
    sockets: asyncio.Queue = asyncio.Queue()
    holds: list[asyncio.Event] = []

    async def handler(sock):
        ev = asyncio.Event()
        holds.append(ev)
        await sockets.put((sock, ev))
        await ev.wait()

    reply = struct.pack(f"<{len(REPLY_TONE)}h", *REPLY_TONE)
    async with serve(handler, "127.0.0.1", 0, compression=None) as server:
        port = server.sockets[0].getsockname()[1]
        with provision(f"http://10.0.2.2:{port}"):
            async with breadboard(panel="tft", realtime=False) as bench:
                try:
                    sock, ev = await asyncio.wait_for(sockets.get(), timeout=30)
                    await recv_kind(sock, "hello")
                    await bench.sleep(0.2)

                    b1 = len(bench.speaker_pcm)
                    await sock.send(json.dumps({
                        "type": "reply",
                        "turn_id": "ann-dedup-1",
                        "text": "First delivery test.",
                        "final": False,
                        "delivery_id": "dup-test-1",
                        "announcement": True,
                    }))
                    for off in range(0, len(reply), 640):
                        await sock.send(reply[off : off + 640])
                    await sock.send(json.dumps({
                        "type": "reply",
                        "turn_id": "ann-dedup-1",
                        "text": "First delivery test.",
                        "final": True,
                        "delivery_id": "dup-test-1",
                        "announcement": True,
                    }))
                    played1 = await recv_kind(sock, "played", timeout=20)
                    await bench.sleep(0.2)
                    a1 = len(bench.speaker_pcm)
                    first_audible = audible_samples(bytes(bench.speaker_pcm[b1:a1]))

                    b2 = len(bench.speaker_pcm)
                    await sock.send(json.dumps({
                        "type": "reply",
                        "turn_id": "ann-dedup-2",
                        "text": "Duplicate delivery test.",
                        "final": False,
                        "delivery_id": "dup-test-1",
                        "replay": True,
                        "announcement": True,
                    }))
                    for off in range(0, len(reply), 640):
                        await sock.send(reply[off : off + 640])
                    await sock.send(json.dumps({
                        "type": "reply",
                        "turn_id": "ann-dedup-2",
                        "text": "Duplicate delivery test.",
                        "final": True,
                        "delivery_id": "dup-test-1",
                        "replay": True,
                        "announcement": True,
                    }))
                    played2 = await recv_kind(sock, "played", timeout=10)
                    await bench.sleep(0.3)
                    a2 = len(bench.speaker_pcm)
                    dup_audible = audible_samples(bytes(bench.speaker_pcm[b2:a2]))
                    dedup_lines = [l for l in bench.link.lines if "delivery" in l or "dup-test-1" in l]
                    return {
                        "played1": played1,
                        "first_audible_samples": first_audible,
                        "played2": played2,
                        "duplicate_audible_samples": dup_audible,
                        "dedup_lines": dedup_lines,
                        "pass": played1.get("delivery_id") == "dup-test-1" and played2.get("delivery_id") == "dup-test-1" and first_audible > 1000 and dup_audible == 0,
                    }
                finally:
                    for h in holds:
                        h.set()


def test_events_stream_drop_reconnect() -> dict:
    session = f"{os.environ['AGENT_BROWSER_SESSION']}-usim-faults"
    exe = "/Users/sudarshan/.blob/app.blob.cloud/state/agent-bin/agent-browser"
    settings = json.loads(Path(".local/slate-usim-faults.json").read_text())
    base = settings["url"].rstrip("/")

    def ab(*args: str) -> str:
        res = subprocess.run([exe, "--session", session, "--pin-tab", *args], capture_output=True, text=True, timeout=45)
        if res.returncode != 0:
            raise RuntimeError(res.stderr + res.stdout)
        return res.stdout.strip()

    ab("set", "viewport", "1280", "800")
    ab("open", f"{base}/#/")
    ab("wait", "1500")
    ab(
        "eval",
        """(() => {
          window.__wsLog = [];
          const OrigWS = window.WebSocket;
          window.WebSocket = function(url, proto) {
            const ws = proto ? new OrigWS(url, proto) : new OrigWS(url);
            window.__lastWs = ws;
            window.__wsLog.push({ event: 'created', url: String(url), t: Date.now() });
            ws.addEventListener('open', () => window.__wsLog.push({ event: 'open', t: Date.now() }));
            ws.addEventListener('close', e => window.__wsLog.push({ event: 'close', code: e.code, t: Date.now() }));
            return ws;
          };
          window.WebSocket.prototype = OrigWS.prototype;
        })()""",
    )
    ab("eval", "window.dispatchEvent(new Event('offline')); setTimeout(() => window.dispatchEvent(new Event('online')), 200);")
    ab("wait", "2000")
    ab("eval", "if (window.__lastWs) window.__lastWs.close(1000, 'sim drop');")
    ab("wait", "3000")
    raw = ab("eval", "JSON.stringify(window.__wsLog)")
    log = json.loads(json.loads(raw)) if raw.startswith('"') else json.loads(raw)
    opens = [e for e in log if e.get("event") == "open"]
    closes = [e for e in log if e.get("event") == "close"]
    return {
        "ws_log": log,
        "open_count": len(opens),
        "close_count": len(closes),
        "auto_reconnected": len(opens) >= 2 and len(closes) >= 1,
    }


async def main() -> None:
    res = {
        "timestamp": time.time(),
        "s2_delivery_dedup_fixed": await test_dedup(),
        "s8_events_ws_drop_reconnect": test_events_stream_drop_reconnect(),
    }
    OUT.write_text(json.dumps(res, indent=2))
    print(json.dumps(res, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
