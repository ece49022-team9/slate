import asyncio
import hashlib
import json
import os
import secrets
import time
import wave
from pathlib import Path

import httpx
import websockets
from websockets.exceptions import ConnectionClosed, InvalidStatus

SETTINGS = Path(".local/slate-usim-faults.json")
AUDIO_DIR = Path("/tmp/usim-faults-scratch/audio")
OUT = Path("experiments/usim/faults/logs/cloud_faults.json")


def load_settings() -> dict:
    return json.loads(SETTINGS.read_text())


def ws_url(base: str) -> str:
    return base.rstrip("/").replace("https://", "wss://").replace("http://", "ws://") + "/api/device/socket"


def owner_client(settings: dict) -> httpx.Client:
    client = httpx.Client(base_url=settings["url"].rstrip("/"), timeout=60)
    invite = client.post(
        "/api/owner/invites",
        headers={"Authorization": f"Bearer {settings['owner_key']}"},
    )
    invite.raise_for_status()
    code = invite.json()["link"].rsplit("#invite=", 1)[1]
    signed = client.post(
        "/api/owner/session",
        json={"invite": code},
        headers={"X-Slate-Request": "1"},
    )
    signed.raise_for_status()
    return client


def register_device(client: httpx.Client, name: str, hardware_id: str) -> tuple[dict, str]:
    token = secrets.token_urlsafe(32)
    verifier = hashlib.sha256(token.encode()).hexdigest()
    resp = client.post(
        "/api/devices",
        json={
            "verifier": verifier,
            "hardware_id": hardware_id,
            "name": name,
            "replace": True,
        },
        headers={"X-Slate-Request": "1"},
    )
    resp.raise_for_status()
    return resp.json(), token


def read_wav_pcm(path: Path) -> bytes:
    with wave.open(str(path), "rb") as wf:
        assert wf.getframerate() == 16000
        assert wf.getnchannels() == 1
        assert wf.getsampwidth() == 2
        return wf.readframes(wf.getnframes())


async def send_turn_audio(ws, turn_id: str, pcm: bytes) -> None:
    await ws.send(json.dumps({"type": "start", "turn_id": turn_id}))
    chunk = 640
    for i in range(0, len(pcm), chunk):
        await ws.send(pcm[i : i + chunk])
        await asyncio.sleep(0.015)
    await ws.send(json.dumps({"type": "end", "turn_id": turn_id}))


async def probe_plrr13(settings: dict, client: httpx.Client) -> dict:
    url = ws_url(settings["url"])
    base = settings["url"].rstrip("/")
    results = {}

    async def try_ws(label: str, headers: dict | None, first_frame: str | None = None, compression="deflate") -> dict:
        info: dict = {"label": label}
        try:
            async with websockets.connect(url, additional_headers=headers or {}, open_timeout=20, compression=compression) as ws:
                info["handshake_accepted"] = True
                frames = []
                if first_frame is not None:
                    await ws.send(first_frame)
                try:
                    async with asyncio.timeout(5):
                        while True:
                            msg = await ws.recv()
                            frames.append(msg if isinstance(msg, str) else f"<bytes:{len(msg)}>")
                except ConnectionClosed as exc:
                    info["close_code"] = exc.rcvd.code if exc.rcvd else exc.code
                    info["close_reason"] = exc.rcvd.reason if exc.rcvd else exc.reason
                except TimeoutError:
                    info["timed_out_open"] = True
                info["frames"] = frames
        except InvalidStatus as exc:
            info["handshake_accepted"] = False
            info["http_status"] = exc.response.status_code
        except ConnectionClosed as exc:
            info["handshake_accepted"] = True
            info["close_code"] = exc.rcvd.code if exc.rcvd else exc.code
            info["close_reason"] = exc.rcvd.reason if exc.rcvd else exc.reason
        except Exception as exc:
            info["error"] = repr(exc)
        return info

    results["missing_token"] = await try_ws("missing_token", {}, compression=None)
    results["forged_token"] = await try_ws("forged_token", {"Authorization": "Bearer forged-bogus-token-000000"}, compression=None)

    dev, dev_token = register_device(client, "RevokeProbe", "aa11bb22cc33")
    del_resp = client.delete(f"/api/devices/{dev['id']}", headers={"X-Slate-Request": "1"})
    del_resp.raise_for_status()
    results["revoked_token"] = await try_ws("revoked_token", {"Authorization": f"Bearer {dev_token}"}, compression=None)

    results["bad_first_frame"] = await try_ws(
        "bad_first_frame",
        {"Authorization": f"Bearer {settings['device_token']}"},
        first_frame=json.dumps({"type": "start", "turn_id": "bad"}),
        compression=None,
    )
    results["browser_deflate_compression_bug"] = await try_ws(
        "browser_deflate_compression_bug",
        {"Authorization": f"Bearer {settings['device_token']}"},
        first_frame=json.dumps({"type": "hello", "mcu": "browser", "rate": 16000, "speaker_rate": 16000, "codec": "pcm"}),
        compression="deflate",
    )

    http_checks = {}
    with httpx.Client(base_url=base, timeout=20) as anon:
        for name, method, path, hdrs in [
            ("devices_no_auth", "GET", "/api/devices", {}),
            ("reports_no_auth", "GET", "/api/voice/reports", {}),
            ("reports_forged", "GET", "/api/voice/reports", {"Authorization": "Bearer forged-123"}),
            ("reports_revoked", "GET", "/api/voice/reports", {"Authorization": f"Bearer {dev_token}"}),
            ("approvals_no_auth", "POST", "/api/approvals/req-1", {"X-Slate-Request": "1"}),
            ("tasks_forged", "GET", "/api/tasks", {"Authorization": "Bearer forged-123"}),
        ]:
            r = anon.request(method, path, headers=hdrs, json={"run_id": "r", "choice": "once"} if method == "POST" else None)
            http_checks[name] = {"status": r.status_code, "body": r.text[:200]}
    results["http_checks"] = http_checks
    return results


async def probe_two_slates(settings: dict, client: httpx.Client) -> dict:
    url = ws_url(settings["url"])
    dev_a, tok_a = register_device(client, "Slate Alpha", "1122334455aa")
    dev_b, tok_b = register_device(client, "Slate Beta", "1122334455bb")
    hello = json.dumps({"type": "hello", "mcu": "esp32-s3", "rate": 16000, "speaker_rate": 16000, "speaker_buffer_ms": 256, "codec": "pcm"})
    result: dict = {"dev_a": dev_a["id"], "dev_b": dev_b["id"]}
    try:
        async with websockets.connect(url, additional_headers={"Authorization": f"Bearer {tok_a}"}, open_timeout=20, compression=None) as ws_a:
            await ws_a.send(hello)
            await asyncio.sleep(0.6)
            devices_after_a = {d["id"]: d["online"] for d in client.get("/api/devices").json()}
            result["online_after_a"] = devices_after_a

            async with websockets.connect(url, additional_headers={"Authorization": f"Bearer {tok_b}"}, open_timeout=20, compression=None) as ws_b:
                await ws_b.send(hello)
                a_closed = None
                try:
                    async with asyncio.timeout(5):
                        while True:
                            msg = await ws_a.recv()
                            if isinstance(msg, str):
                                result.setdefault("a_frames", []).append(msg)
                except ConnectionClosed as exc:
                    a_closed = {
                        "code": exc.rcvd.code if exc.rcvd else exc.code,
                        "reason": exc.rcvd.reason if exc.rcvd else exc.reason,
                    }
                except TimeoutError:
                    a_closed = {"still_open": True}
                result["a_after_b_connected"] = a_closed
                await asyncio.sleep(0.3)
                devices_after_b = {d["id"]: d["online"] for d in client.get("/api/devices").json()}
                result["online_after_b"] = devices_after_b
    finally:
        client.delete(f"/api/devices/{dev_a['id']}", headers={"X-Slate-Request": "1"})
        client.delete(f"/api/devices/{dev_b['id']}", headers={"X-Slate-Request": "1"})
    return result


async def probe_slow_tool_and_silence(settings: dict) -> dict:
    url = ws_url(settings["url"])
    pcm = read_wav_pcm(AUDIO_DIR / "q_slow_tool.wav")
    hello = json.dumps({
        "type": "hello",
        "mcu": "esp32-s3",
        "rate": 16000,
        "speaker_rate": 16000,
        "speaker_buffer_ms": 256,
        "codec": "pcm",
        "keepalive": True,
    })
    out: dict = {"idle_keepalives_in_12s": [], "turn_events": [], "audio_bytes": 0}
    async with websockets.connect(url, additional_headers={"Authorization": f"Bearer {settings['device_token']}"}, open_timeout=20, compression=None) as ws:
        await ws.send(hello)
        t0 = time.monotonic()
        try:
            async with asyncio.timeout(12):
                while True:
                    msg = await ws.recv()
                    if isinstance(msg, str):
                        out["idle_keepalives_in_12s"].append({"t": round(time.monotonic() - t0, 2), "frame": json.loads(msg)})
        except TimeoutError:
            pass

        turn_id = f"slow-{secrets.token_hex(4)}"
        t_start = time.monotonic()
        await send_turn_audio(ws, turn_id, pcm)
        t_end_sent = time.monotonic()
        first_audio_t = None
        try:
            async with asyncio.timeout(90):
                while True:
                    msg = await ws.recv()
                    dt = round(time.monotonic() - t_end_sent, 2)
                    if isinstance(msg, bytes):
                        out["audio_bytes"] += len(msg)
                        if first_audio_t is None:
                            first_audio_t = dt
                    else:
                        doc = json.loads(msg)
                        out["turn_events"].append({"dt": dt, "frame": doc})
                        if doc.get("type") == "reply" and doc.get("final"):
                            if doc.get("delivery_id"):
                                await ws.send(json.dumps({"type": "played", "delivery_id": doc["delivery_id"]}))
                            break
                        if doc.get("type") in ("error", "cancelled"):
                            break
        except TimeoutError:
            out["timed_out"] = True
        out["first_audio_after_end_s"] = first_audio_t
        out["total_s"] = round(time.monotonic() - t_start, 2)
    return out


async def probe_approvals(settings: dict) -> dict:
    url = ws_url(settings["url"])
    base = settings["url"].rstrip("/")
    pcm_req = read_wav_pcm(AUDIO_DIR / "q_approval.wav")
    pcm_yes = read_wav_pcm(AUDIO_DIR / "q_yes.wav")
    hello = json.dumps({
        "type": "hello",
        "mcu": "esp32-s3",
        "rate": 16000,
        "speaker_rate": 16000,
        "speaker_buffer_ms": 256,
        "codec": "pcm",
    })
    out: dict = {"events": [], "checks": {}}
    async with websockets.connect(url, additional_headers={"Authorization": f"Bearer {settings['device_token']}"}, open_timeout=20, compression=None) as ws:
        await ws.send(hello)
        await asyncio.sleep(0.5)
        turn_id = f"appr-{secrets.token_hex(4)}"
        await send_turn_audio(ws, turn_id, pcm_req)

        approval = None
        try:
            async with asyncio.timeout(75):
                while True:
                    msg = await ws.recv()
                    if isinstance(msg, str):
                        doc = json.loads(msg)
                        out["events"].append(doc)
                        if doc.get("type") == "approval":
                            approval = doc
                            break
                        if doc.get("type") == "reply" and doc.get("final"):
                            break
                        if doc.get("type") in ("error", "cancelled"):
                            break
        except TimeoutError:
            out["approval_timeout"] = True

        out["approval_received"] = approval
        if approval is None:
            return out

        run_id = approval["run_id"]
        req_id = approval["request_id"]
        hdrs = {"Authorization": f"Bearer {settings['device_token']}", "X-Slate-Request": "1"}

        with httpx.Client(base_url=base, timeout=20) as hc:
            r_wrong_run = hc.post(f"/api/approvals/{req_id}", headers=hdrs, json={"run_id": "wrong-run-id", "choice": "once"})
            out["checks"]["http_wrong_run_id"] = {"status": r_wrong_run.status_code, "body": r_wrong_run.text[:200]}

            r_wrong_req = hc.post("/api/approvals/wrong-req-id", headers=hdrs, json={"run_id": run_id, "choice": "once"})
            out["checks"]["http_wrong_request_id"] = {"status": r_wrong_req.status_code, "body": r_wrong_req.text[:200]}

            r_always = hc.post(f"/api/approvals/{req_id}", headers=hdrs, json={"run_id": run_id, "choice": "always"})
            out["checks"]["http_broad_always"] = {"status": r_always.status_code, "body": r_always.text[:200]}

            r_session = hc.post(f"/api/approvals/{req_id}", headers=hdrs, json={"run_id": run_id, "choice": "session"})
            out["checks"]["http_broad_session"] = {"status": r_session.status_code, "body": r_session.text[:200]}

        await ws.send(json.dumps({"type": "approve", "turn_id": turn_id, "run_id": "wrong-run", "request_id": req_id, "choice": "once"}))
        await ws.send(json.dumps({"type": "approve", "turn_id": turn_id, "run_id": run_id, "request_id": req_id, "choice": "always"}))
        ws_rejections = []
        try:
            async with asyncio.timeout(5):
                while len(ws_rejections) < 2:
                    msg = await ws.recv()
                    if isinstance(msg, str):
                        doc = json.loads(msg)
                        out["events"].append(doc)
                        if doc.get("type") in ("error", "approval_moot"):
                            ws_rejections.append(doc)
        except TimeoutError:
            pass
        out["checks"]["ws_rejections"] = ws_rejections

        turn_yes = f"yes-{secrets.token_hex(4)}"
        await send_turn_audio(ws, turn_yes, pcm_yes)
        yes_events = []
        try:
            async with asyncio.timeout(45):
                while True:
                    msg = await ws.recv()
                    if isinstance(msg, str):
                        doc = json.loads(msg)
                        yes_events.append(doc)
                        if doc.get("type") == "reply" and doc.get("final"):
                            break
                        if doc.get("type") in ("error", "cancelled"):
                            break
        except TimeoutError:
            pass
        out["checks"]["spoken_yes_turn"] = yes_events

        await asyncio.sleep(1.0)
        await ws.send(json.dumps({"type": "approve", "turn_id": turn_id, "run_id": run_id, "request_id": req_id, "choice": "once"}))
        moot_events = []
        moot_audio = 0
        try:
            async with asyncio.timeout(25):
                while True:
                    msg = await ws.recv()
                    if isinstance(msg, bytes):
                        moot_audio += len(msg)
                    else:
                        doc = json.loads(msg)
                        moot_events.append(doc)
                        if doc.get("type") == "reply" and doc.get("final"):
                            if doc.get("delivery_id"):
                                await ws.send(json.dumps({"type": "played", "delivery_id": doc["delivery_id"]}))
                            break
        except TimeoutError:
            pass
        out["checks"]["late_after_supersede"] = {"events": moot_events, "audio_bytes": moot_audio}

        with httpx.Client(base_url=base, timeout=20) as hc:
            r_http_late = hc.post(f"/api/approvals/{req_id}", headers=hdrs, json={"run_id": run_id, "choice": "once"})
            out["checks"]["http_late_moot"] = {"status": r_http_late.status_code, "body": r_http_late.text[:200]}
            tasks_snap = hc.get("/api/tasks", headers=hdrs).json()
            out["tasks_snapshot"] = tasks_snap

    return out


async def main() -> None:
    settings = load_settings()
    client = owner_client(settings)
    report: dict = {"url": settings["url"], "timestamp": time.time()}
    try:
        print("Running PLRR-13 probe...", flush=True)
        report["plrr13"] = await probe_plrr13(settings, client)
        print("PLRR-13 done.", flush=True)

        print("Running Two Slates collision probe...", flush=True)
        report["two_slates_f22e3d1"] = await probe_two_slates(settings, client)
        print("Two Slates done.", flush=True)

        print("Running Slow Tool + Idle Silence probe...", flush=True)
        report["slow_tool_and_silence"] = await probe_slow_tool_and_silence(settings)
        print("Slow Tool done.", flush=True)

        print("Running Approval Faults & Moot probe...", flush=True)
        report["approvals"] = await probe_approvals(settings)
        print("Approvals done.", flush=True)
    finally:
        client.close()
        OUT.parent.mkdir(parents=True, exist_ok=True)
        OUT.write_text(json.dumps(report, indent=2))
        print(f"Saved {OUT}", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
