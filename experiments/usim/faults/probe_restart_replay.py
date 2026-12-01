import asyncio
import json
import os
import secrets
import subprocess
import time
import wave
from pathlib import Path

import httpx
import modal
import websockets
from slate.tasks.ledger import Ledger
from slate.tasks.service import Delivery, Tasks
from slate.tasks.store import ModalStore

SETTINGS = Path(".local/slate-usim-faults.json")
AUDIO_DIR = Path("/tmp/usim-faults-scratch/audio")
OUT = Path("experiments/usim/faults/logs/restart_replay.json")


def read_wav_pcm(path: Path) -> bytes:
    with wave.open(str(path), "rb") as wf:
        return wf.readframes(wf.getnframes())


def ws_url(base: str) -> str:
    return base.rstrip("/").replace("https://", "wss://") + "/api/device/socket"


async def send_turn_audio(ws, turn_id: str, pcm: bytes) -> None:
    await ws.send(json.dumps({"type": "start", "turn_id": turn_id}))
    for i in range(0, len(pcm), 640):
        await ws.send(pcm[i : i + 640])
        await asyncio.sleep(0.015)
    await ws.send(json.dumps({"type": "end", "turn_id": turn_id}))


class FakeListener:
    def __init__(self, ack: bool) -> None:
        self.closed = False
        self.ack = ack
        self.received: list[dict] = []
        self.tasks: Tasks | None = None

    async def deliver(self, item: Delivery) -> str:
        self.received.append(
            {
                "delivery_id": item.delivery_id,
                "task_id": item.task_id,
                "kind": item.kind,
                "replay": item.replay,
                "text": item.text,
            }
        )
        if self.ack and self.tasks is not None:
            await self.tasks.played(item.delivery_id)
        return "sent"

    async def clear(self, request_id: str) -> bool:
        return True


class ControlledAgent:
    def __init__(self, counts: dict[str, int], block_event: asyncio.Event | None) -> None:
        self.run_id = f"run-{secrets.token_hex(4)}"
        self.counts = counts
        self.block_event = block_event

    async def run(self, message: str, progress=None, **kwargs) -> str:
        if "NON_RO_BLOCK" in message:
            self.counts["non_ro"] = self.counts.get("non_ro", 0) + 1
            if self.block_event is not None:
                await self.block_event.wait()
            return "Non-RO finished"
        if "RO_BLOCK" in message:
            self.counts["ro"] = self.counts.get("ro", 0) + 1
            if self.counts["ro"] == 1 and self.block_event is not None:
                await self.block_event.wait()
            return "Read-only lookup completed cleanly after restart."
        if "FAIL_UNSPOKEN" in message:
            self.counts["fail_unspoken"] = self.counts.get("fail_unspoken", 0) + 1
            raise RuntimeError("Simulated upstream failure")
        self.counts["ok_unspoken"] = self.counts.get("ok_unspoken", 0) + 1
        return "Finished while offline."

    async def approve(self, run_id: str, request_id: str, choice: str) -> None:
        pass

    async def close(self) -> None:
        pass


async def probe_modal_dict_restart() -> dict:
    dict_name = f"slate-usim-faults-restart-{secrets.token_hex(4)}"
    store1 = ModalStore(dict_name)
    counts: dict[str, int] = {}
    block1 = asyncio.Event()
    now = [time.time()]
    clock = lambda: now[0]
    result: dict = {"dict_name": dict_name}

    try:
        ledger1 = Ledger(store1, boot="boot-1", clock=clock)
        svc1 = Tasks(ledger1, lambda: ControlledAgent(counts, block1), clock=clock)
        await svc1.start()

        t_ok = await ledger1.accept(title="Finished offline task", request="OK_UNSPOKEN", read_only=True, turn_id="t1", key="k-ok")
        t_fail = await ledger1.accept(title="Failed offline task", request="FAIL_UNSPOKEN", read_only=True, turn_id="t2", key="k-fail")
        t_non_ro = await ledger1.accept(title="Action task mid-flight", request="NON_RO_BLOCK", read_only=False, turn_id="t3", key="k-nonro")
        t_ro = await ledger1.accept(title="Read-only task mid-flight", request="RO_BLOCK", read_only=True, turn_id="t4", key="k-ro")
        for t in (t_ok, t_fail, t_non_ro, t_ro):
            svc1.launch(t)

        for _ in range(40):
            s_ok = await ledger1.task(t_ok.id)
            s_fail = await ledger1.task(t_fail.id)
            s_nr = await ledger1.task(t_non_ro.id)
            s_ro = await ledger1.task(t_ro.id)
            if (
                s_ok and s_ok.state == "finished"
                and s_fail and s_fail.state == "failed"
                and s_nr and s_nr.state == "running"
                and s_ro and s_ro.state == "running"
            ):
                break
            await asyncio.sleep(0.25)

        result["before_crash_states"] = {
            "ok_unspoken": (await ledger1.task(t_ok.id)).state,
            "fail_unspoken": (await ledger1.task(t_fail.id)).state,
            "non_ro": (await ledger1.task(t_non_ro.id)).state,
            "ro": (await ledger1.task(t_ro.id)).state,
        }
        result["counts_before_crash"] = dict(counts)

        for loop_task in svc1.loops:
            loop_task.cancel()
        for run_task in list(svc1.running.values()):
            run_task.cancel()
        await asyncio.gather(*svc1.loops, *svc1.running.values(), return_exceptions=True)

        now[0] += 120.0

        store2 = ModalStore(dict_name)
        ledger2 = Ledger(store2, boot="boot-2", clock=clock)
        svc2 = Tasks(ledger2, lambda: ControlledAgent(counts, None), clock=clock)
        await svc2.start()

        for _ in range(40):
            s_ro2 = await ledger2.task(t_ro.id)
            s_nr2 = await ledger2.task(t_non_ro.id)
            if s_ro2 and s_ro2.state == "finished" and s_nr2 and s_nr2.state == "interrupted":
                break
            await asyncio.sleep(0.25)

        result["after_restart_states"] = {
            "ok_unspoken": (await ledger2.task(t_ok.id)).state,
            "fail_unspoken": (await ledger2.task(t_fail.id)).state,
            "non_ro": (await ledger2.task(t_non_ro.id)).state,
            "ro": (await ledger2.task(t_ro.id)).state,
        }
        result["counts_after_restart"] = dict(counts)

        conn1 = FakeListener(ack=False)
        conn1.tasks = svc2
        svc2.connect(conn1)
        await asyncio.sleep(3.0)
        svc2.disconnect(conn1)
        result["conn1_unacked_deliveries"] = conn1.received

        conn2 = FakeListener(ack=True)
        conn2.tasks = svc2
        svc2.connect(conn2)
        await asyncio.sleep(3.0)
        svc2.disconnect(conn2)
        result["conn2_acked_replays"] = conn2.received

        conn3 = FakeListener(ack=True)
        conn3.tasks = svc2
        svc2.connect(conn3)
        await asyncio.sleep(1.5)
        svc2.disconnect(conn3)
        result["conn3_after_played"] = conn3.received

        await svc2.close()
    finally:
        try:
            await modal.Dict.objects.delete.aio(dict_name, allow_missing=True)
            result["dict_cleaned_up"] = True
        except Exception as exc:
            result["dict_cleanup_error"] = repr(exc)
    return result


async def probe_idle_approval_moot(settings: dict) -> dict:
    url = ws_url(settings["url"])
    pcm_req = read_wav_pcm(AUDIO_DIR / "q_approval.wav")
    hello = json.dumps({
        "type": "hello",
        "mcu": "esp32-s3",
        "rate": 16000,
        "speaker_rate": 16000,
        "speaker_buffer_ms": 256,
        "codec": "pcm",
    })
    out: dict = {"events": [], "moot_announcement": [], "moot_audio_bytes": 0}
    async with websockets.connect(url, additional_headers={"Authorization": f"Bearer {settings['device_token']}"}, open_timeout=20, compression=None) as ws:
        await ws.send(hello)
        await asyncio.sleep(0.5)
        turn_id = f"moot-{secrets.token_hex(4)}"
        await send_turn_audio(ws, turn_id, pcm_req)

        approval = None
        async with asyncio.timeout(60):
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

        out["approval"] = approval
        if approval is None:
            return out

        await ws.send(json.dumps({"type": "cancel", "turn_id": turn_id}))
        try:
            async with asyncio.timeout(8):
                while True:
                    msg = await ws.recv()
                    if isinstance(msg, str):
                        doc = json.loads(msg)
                        out["events"].append(doc)
                        if doc.get("type") == "cancelled":
                            break
        except TimeoutError:
            pass

        await asyncio.sleep(1.5)
        await ws.send(json.dumps({
            "type": "approve",
            "turn_id": turn_id,
            "run_id": approval["run_id"],
            "request_id": approval["request_id"],
            "choice": "once",
        }))

        try:
            async with asyncio.timeout(30):
                while True:
                    msg = await ws.recv()
                    if isinstance(msg, bytes):
                        out["moot_audio_bytes"] += len(msg)
                    else:
                        doc = json.loads(msg)
                        out["moot_announcement"].append(doc)
                        if doc.get("type") == "reply" and doc.get("final"):
                            if doc.get("delivery_id"):
                                await ws.send(json.dumps({"type": "played", "delivery_id": doc["delivery_id"]}))
                            break
        except TimeoutError:
            out["moot_timeout"] = True
    return out


async def probe_live_redeploy_replay(settings: dict) -> dict:
    url = ws_url(settings["url"])
    base = settings["url"].rstrip("/")
    pcm_bg = read_wav_pcm(AUDIO_DIR / "q_bg_task.wav")
    hello = json.dumps({
        "type": "hello",
        "mcu": "esp32-s3",
        "rate": 16000,
        "speaker_rate": 16000,
        "speaker_buffer_ms": 256,
        "codec": "pcm",
    })
    out: dict = {"submit_events": [], "reconnect1_events": [], "reconnect2_events": [], "reconnect1_audio": 0}
    async with websockets.connect(url, additional_headers={"Authorization": f"Bearer {settings['device_token']}"}, open_timeout=20, compression=None) as ws:
        await ws.send(hello)
        await asyncio.sleep(0.5)
        turn_id = f"bg-{secrets.token_hex(4)}"
        await send_turn_audio(ws, turn_id, pcm_bg)
        try:
            async with asyncio.timeout(60):
                while True:
                    msg = await ws.recv()
                    if isinstance(msg, str):
                        doc = json.loads(msg)
                        out["submit_events"].append(doc)
                        if doc.get("type") == "reply" and doc.get("final"):
                            break
        except TimeoutError:
            out["submit_timeout"] = True

    hdrs = {"Authorization": f"Bearer {settings['device_token']}"}
    with httpx.Client(base_url=base, timeout=30) as hc:
        for _ in range(30):
            snap = hc.get("/api/tasks", headers=hdrs).json()
            tasks = snap.get("tasks", [])
            out["tasks_before_redeploy"] = tasks
            if tasks and all(t["state"] in ("finished", "failed", "interrupted") for t in tasks):
                break
            await asyncio.sleep(2.0)

    env = dict(os.environ)
    env["PATH"] = env.get("PATH", "") + f":{Path.home()}/.local/bin:/opt/homebrew/bin"
    t_dep = time.monotonic()
    res = subprocess.run(
        ["make", "cloud-deploy", "APP=slate-usim-faults"],
        capture_output=True,
        text=True,
        env=env,
        timeout=300,
    )
    out["redeploy_rc"] = res.returncode
    out["redeploy_s"] = round(time.monotonic() - t_dep, 2)
    if res.returncode != 0:
        out["redeploy_err"] = res.stderr[-800:]
        return out

    await asyncio.sleep(5.0)

    async with websockets.connect(url, additional_headers={"Authorization": f"Bearer {settings['device_token']}"}, open_timeout=60, compression=None) as ws:
        await ws.send(hello)
        try:
            async with asyncio.timeout(45):
                while True:
                    msg = await ws.recv()
                    if isinstance(msg, bytes):
                        out["reconnect1_audio"] += len(msg)
                    else:
                        doc = json.loads(msg)
                        out["reconnect1_events"].append(doc)
                        if doc.get("type") == "reply" and doc.get("final") and doc.get("delivery_id"):
                            break
        except TimeoutError:
            out["reconnect1_timeout"] = True

    await asyncio.sleep(1.0)

    async with websockets.connect(url, additional_headers={"Authorization": f"Bearer {settings['device_token']}"}, open_timeout=30, compression=None) as ws:
        await ws.send(hello)
        try:
            async with asyncio.timeout(45):
                while True:
                    msg = await ws.recv()
                    if isinstance(msg, str):
                        doc = json.loads(msg)
                        out["reconnect2_events"].append(doc)
                        if doc.get("type") == "reply" and doc.get("final") and doc.get("delivery_id"):
                            await ws.send(json.dumps({"type": "played", "delivery_id": doc["delivery_id"]}))
                            await asyncio.sleep(1.0)
                            break
        except TimeoutError:
            out["reconnect2_timeout"] = True

    await asyncio.sleep(1.0)
    out["reconnect3_after_played"] = []
    async with websockets.connect(url, additional_headers={"Authorization": f"Bearer {settings['device_token']}"}, open_timeout=30, compression=None) as ws:
        await ws.send(hello)
        try:
            async with asyncio.timeout(5):
                while True:
                    msg = await ws.recv()
                    if isinstance(msg, str):
                        out["reconnect3_after_played"].append(json.loads(msg))
        except TimeoutError:
            pass

    return out


async def main() -> None:
    settings = json.loads(SETTINGS.read_text())
    report: dict = {"timestamp": time.time()}
    try:
        print("Part A: Modal Dict server restart & replay...", flush=True)
        report["modal_dict_restart"] = await probe_modal_dict_restart()
        print("Part A done.", flush=True)

        print("Part B: Clean idle approval_moot spoken announcement...", flush=True)
        report["idle_approval_moot"] = await probe_idle_approval_moot(settings)
        print("Part B done.", flush=True)

        print("Part C: Live slate-usim-faults background task + redeploy + replay...", flush=True)
        report["live_redeploy_replay"] = await probe_live_redeploy_replay(settings)
        print("Part C done.", flush=True)
    finally:
        OUT.parent.mkdir(parents=True, exist_ok=True)
        OUT.write_text(json.dumps(report, indent=2))
        print(f"Saved {OUT}", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
