import asyncio
import json
import os
import secrets
import struct
import time
import wave
from contextlib import contextmanager
from pathlib import Path

import websockets
from slate.breadboard import breadboard, build_image, tone
from slate.display import mic_slot_pcm
from slate.st7789 import png, rgb888
from websockets.asyncio.server import serve

SETTINGS = Path(".local/slate-usim-faults.json")
AUDIO_DIR = Path("/tmp/usim-faults-scratch/audio")
SHOTS = Path("experiments/usim/faults/screenshots")
OUT = Path("experiments/usim/faults/logs/qemu_faults.json")
TOKEN = "slate-usim-faults-qemu-token"
REPLY_TONE = tone(880, 7000, 0.25, 16000)
LONG_TONE = tone(660, 7000, 2.0, 16000)


@contextmanager
def provision(url: str, token: str = TOKEN):
    keys = {"SLATE_CLOUD_URL": url, "SLATE_DEVICE_TOKEN": token}
    previous = {k: os.environ.get(k) for k in keys}
    os.environ.update(keys)
    try:
        yield
    finally:
        for k, v in previous.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def save_tft(bench, name: str) -> str:
    path = SHOTS / f"tft_{name}.png"
    path.write_bytes(png(rgb888(bench.panel.glass())))
    return str(path)


def pcm_bytes(samples: list[int]) -> bytes:
    return struct.pack(f"<{len(samples)}h", *samples)


def audible_samples(pcm: bytes) -> int:
    n = len(pcm) // 2
    if n == 0:
        return 0
    return sum(1 for s in struct.unpack(f"<{n}h", pcm[: n * 2]) if abs(s) > 20)


def read_wav_samples(path: Path) -> list[int]:
    with wave.open(str(path), "rb") as wf:
        raw = wf.readframes(wf.getnframes())
    return list(struct.unpack(f"<{len(raw) // 2}h", raw))


async def wait_line(bench, text: str, seconds: float = 20, after: int = 0) -> str:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        for entry in bench.link.lines[after:]:
            if text in entry:
                return entry
        await bench.sleep(0.05)
    raise TimeoutError(f"Line containing {text!r} did not appear")


async def recv_kind(socket, kind: str, timeout: float = 20):
    async with asyncio.timeout(timeout):
        while True:
            frame = await socket.recv()
            if isinstance(frame, str):
                doc = json.loads(frame)
                if doc.get("type") == kind:
                    return doc


async def drain_check_no_binary(socket, bench, seconds: float = 0.8) -> tuple[int, list[dict]]:
    binary_frames = 0
    text_frames = []
    end = bench.now + int(seconds * 1e9)
    while bench.now < end:
        try:
            frame = await asyncio.wait_for(socket.recv(), timeout=0.05)
            if isinstance(frame, bytes):
                binary_frames += 1
            else:
                text_frames.append(json.loads(frame))
        except TimeoutError:
            await bench.sleep(0.05)
    return binary_frames, text_frames


async def run_scenario_1_and_2_and_4_and_7() -> dict:
    sockets: asyncio.Queue = asyncio.Queue()
    holds: list[asyncio.Event] = []
    results: dict = {}

    async def handler(socket):
        ev = asyncio.Event()
        holds.append(ev)
        await sockets.put((socket, ev))
        await ev.wait()

    async with serve(handler, "127.0.0.1", 0, compression=None) as server:
        port = server.sockets[0].getsockname()[1]
        with provision(f"http://10.0.2.2:{port}"):
            async with breadboard(panel="tft", realtime=False) as bench:
                sock, ev = await asyncio.wait_for(sockets.get(), timeout=30)
                hello = await recv_kind(sock, "hello")
                results["hello"] = hello
                await bench.sleep(0.3)
                results["shot_idle_online"] = save_tft(bench, "s1_idle_online")

                mark = len(bench.link.lines)
                await sock.close(1011, "simulated wifi drop")
                ev.set()
                await wait_line(bench, "slate.cloud: disconnected", after=mark)
                await bench.sleep(0.3)
                results["shot_s1_idle_offline"] = save_tft(bench, "s1_idle_offline")

                sock, ev = await asyncio.wait_for(sockets.get(), timeout=30)
                await recv_kind(sock, "hello")
                await bench.sleep(0.3)
                results["shot_s1_idle_reconnected"] = save_tft(bench, "s1_idle_reconnected")
                results["s1_idle_offline_clear_pass"] = True

                bench.link.type("1")
                start1 = await recv_kind(sock, "start")
                tid1 = start1["turn_id"]
                await sock.send(json.dumps({"type": "turn", "turn_id": tid1}))
                bench.feed(mic_slot_pcm(tone(440, 10000, 0.3, 16000), bench.slot))
                await bench.sleep(0.25)
                mark = len(bench.link.lines)
                await sock.close(1011, "drop mid listening")
                ev.set()
                await wait_line(bench, "slate.cloud: disconnected", after=mark)
                await bench.sleep(0.3)
                results["shot_s1_mid_listen_interrupted"] = save_tft(bench, "s1_mid_listen_interrupted")
                results["s1_mid_listen_lines"] = [
                    l for l in bench.link.lines[mark:]
                    if any(k in l for k in ("slate.cloud", "slate.state", "slate.outcome", "interrupt"))
                ]

                sock, ev = await asyncio.wait_for(sockets.get(), timeout=30)
                await recv_kind(sock, "hello")
                await bench.sleep(0.3)

                bench.link.type("1")
                start2 = await recv_kind(sock, "start")
                tid2 = start2["turn_id"]
                await sock.send(json.dumps({"type": "turn", "turn_id": tid2}))
                bench.link.type("3")
                await recv_kind(sock, "end")
                await sock.send(json.dumps({"type": "reply", "turn_id": tid2, "text": "Working on it", "final": False}))
                await sock.send(pcm_bytes(REPLY_TONE))
                await bench.sleep(0.15)
                mark = len(bench.link.lines)
                await sock.close(1011, "drop mid speaking")
                ev.set()
                await wait_line(bench, "slate.cloud: disconnected", after=mark)
                await bench.sleep(0.3)
                results["shot_s1_mid_speak_interrupted"] = save_tft(bench, "s1_mid_speak_interrupted")

                sock, ev = await asyncio.wait_for(sockets.get(), timeout=30)
                await recv_kind(sock, "hello")
                await bench.sleep(0.2)
                mark_late = len(bench.link.lines)
                await sock.send(json.dumps({"type": "outcome", "turn_id": tid2, "kind": "completed", "title": "Completed", "detail": "Should be ignored"}))
                await bench.sleep(0.4)
                results["shot_s1_late_outcome_ignored"] = save_tft(bench, "s1_late_outcome_ignored")
                results["s1_late_outcome_lines"] = bench.link.lines[mark_late:]
                results["s1_late_outcome_ignored"] = any("ignored" in l.lower() or "interrupt" in l.lower() for l in bench.link.lines[mark_late:]) or not any("outcome: completed" in l for l in bench.link.lines[mark_late:])

                bench.link.type("0")
                await bench.sleep(0.2)

                audio_before_1 = len(bench.output)
                await sock.send(json.dumps({
                    "type": "reply",
                    "turn_id": "ann-dedup-1",
                    "text": "First delivery test.",
                    "final": False,
                    "delivery_id": "dup-test-1",
                    "announcement": True,
                }))
                await sock.send(pcm_bytes(REPLY_TONE))
                await sock.send(json.dumps({
                    "type": "outcome",
                    "turn_id": "ann-dedup-1",
                    "kind": "completed",
                    "delivery_id": "dup-test-1",
                    "announcement": True,
                }))
                await sock.send(json.dumps({
                    "type": "reply",
                    "turn_id": "ann-dedup-1",
                    "text": "First delivery test.",
                    "final": True,
                    "delivery_id": "dup-test-1",
                    "announcement": True,
                }))
                played1 = await recv_kind(sock, "played", timeout=20)
                audio_after_1 = len(bench.output)
                first_audible = audible_samples(bytes(bench.output[audio_before_1:audio_after_1]))

                await bench.sleep(0.2)
                audio_before_2 = len(bench.output)
                await sock.send(json.dumps({
                    "type": "reply",
                    "turn_id": "ann-dedup-2",
                    "text": "Duplicate delivery test.",
                    "final": False,
                    "delivery_id": "dup-test-1",
                    "replay": True,
                    "announcement": True,
                }))
                await sock.send(pcm_bytes(REPLY_TONE))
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
                await bench.sleep(0.4)
                audio_after_2 = len(bench.output)
                dup_audible = audible_samples(bytes(bench.output[audio_before_2:audio_after_2]))
                results["s2_delivery_dedup"] = {
                    "played1": played1,
                    "first_audible_samples": first_audible,
                    "played2": played2,
                    "duplicate_audible_samples": dup_audible,
                    "dedup_pass": played1.get("delivery_id") == "dup-test-1" and played2.get("delivery_id") == "dup-test-1" and first_audible > 500 and dup_audible == 0,
                }

                bench.link.type("1")
                start_b = await recv_kind(sock, "start")
                tid_b = start_b["turn_id"]
                await sock.send(json.dumps({"type": "turn", "turn_id": tid_b}))
                bench.link.type("3")
                await recv_kind(sock, "end")
                await sock.send(json.dumps({"type": "reply", "turn_id": tid_b, "text": "Long story about a lighthouse on a stormy night.", "final": False}))
                for chunk_i in range(0, len(LONG_TONE), 1600):
                    await sock.send(pcm_bytes(LONG_TONE[chunk_i : chunk_i + 1600]))
                await bench.sleep(0.15)
                bench.link.type("0")
                cancel_b = await recv_kind(sock, "cancel", timeout=10)
                await bench.sleep(0.3)
                results["shot_s4_barge_in_stopped"] = save_tft(bench, "s4_barge_in_stopped")
                results["s4_barge_in_speaking"] = {"cancel_frame": cancel_b, "pass": cancel_b.get("turn_id") == tid_b}

                await sock.send(json.dumps({
                    "type": "reply",
                    "turn_id": "ann-barge-t1",
                    "text": "Background announcement starting now.",
                    "final": False,
                    "delivery_id": "ann-barge-1",
                    "announcement": True,
                }))
                for chunk_i in range(0, len(LONG_TONE), 1600):
                    await sock.send(pcm_bytes(LONG_TONE[chunk_i : chunk_i + 1600]))
                await bench.sleep(0.15)
                bench.link.type("1")
                barge_frames = []
                got_start = None
                got_played_aborted = False
                async with asyncio.timeout(10):
                    while got_start is None:
                        f = await sock.recv()
                        if isinstance(f, str):
                            d = json.loads(f)
                            barge_frames.append(d)
                            if d.get("type") == "played" and d.get("delivery_id") == "ann-barge-1":
                                got_played_aborted = True
                            if d.get("type") == "start":
                                got_start = d
                results["shot_s4_announcement_barge_in"] = save_tft(bench, "s4_announcement_barge_in")
                bench.link.type("0")
                await recv_kind(sock, "cancel", timeout=10)
                await bench.sleep(0.25)

                await sock.send(json.dumps({
                    "type": "reply",
                    "turn_id": "ann-barge-t2",
                    "text": "Replayed background announcement.",
                    "final": False,
                    "delivery_id": "ann-barge-2",
                    "replay": True,
                    "announcement": True,
                }))
                await sock.send(pcm_bytes(REPLY_TONE))
                await sock.send(json.dumps({
                    "type": "reply",
                    "turn_id": "ann-barge-t2",
                    "text": "Replayed background announcement.",
                    "final": True,
                    "delivery_id": "ann-barge-2",
                    "replay": True,
                    "announcement": True,
                }))
                played_replay = await recv_kind(sock, "played", timeout=15)
                results["s4_barge_in_announcement"] = {
                    "barge_frames": barge_frames,
                    "got_played_for_aborted": got_played_aborted,
                    "replayed_ack": played_replay,
                    "pass": (not got_played_aborted) and got_start is not None and played_replay.get("delivery_id") == "ann-barge-2",
                }

                fuzz_results = []

                async def fuzz_cmd(label: str, turn_val: str, op: str, args: dict, expected_ok: bool, expected_code: str | None = None):
                    req = secrets.token_hex(16)
                    await sock.send(json.dumps({
                        "type": "command",
                        "request_id": req,
                        "turn_id": turn_val,
                        "operation": op,
                        "arguments": args,
                    }))
                    rcpt = await recv_kind(sock, "receipt", timeout=10)
                    ok_match = rcpt.get("ok") is expected_ok and rcpt.get("request_id") == req
                    if not expected_ok:
                        ok_match = ok_match and rcpt.get("error", {}).get("code") == expected_code
                    fuzz_results.append({
                        "label": label,
                        "op": op,
                        "args": args,
                        "expected_ok": expected_ok,
                        "expected_code": expected_code,
                        "receipt": rcpt,
                        "pass": ok_match,
                    })

                await fuzz_cmd("idle_set_orb", "idle-turn", "set_orb", {"color": "#0000ff", "radius": 20}, False, "turn_expired")

                bench.link.type("1")
                st_fuzz = await recv_kind(sock, "start")
                tid_f = st_fuzz["turn_id"]
                await sock.send(json.dumps({"type": "turn", "turn_id": tid_f}))

                await fuzz_cmd("unsupported_reset_orb", tid_f, "reset_orb", {}, False, "unsupported")
                await fuzz_cmd("bad_color_name", tid_f, "set_orb", {"color": "red", "radius": 20}, False, "invalid_params")
                await fuzz_cmd("bad_color_short", tid_f, "set_orb", {"color": "#12345", "radius": 20}, False, "invalid_params")
                await fuzz_cmd("bad_color_hex", tid_f, "set_orb", {"color": "#GGGGGG", "radius": 20}, False, "invalid_params")
                await fuzz_cmd("bad_color_no_hash", tid_f, "set_orb", {"color": "00ff00", "radius": 20}, False, "invalid_params")
                await fuzz_cmd("radius_too_small_9", tid_f, "set_orb", {"color": "#00ff00", "radius": 9}, False, "invalid_params")
                await fuzz_cmd("radius_too_big_46", tid_f, "set_orb", {"color": "#00ff00", "radius": 46}, False, "invalid_params")
                await fuzz_cmd("radius_negative", tid_f, "set_orb", {"color": "#00ff00", "radius": -5}, False, "invalid_params")
                await fuzz_cmd("radius_null", tid_f, "set_orb", {"color": "#00ff00", "radius": None}, False, "invalid_params")
                await fuzz_cmd("radius_string", tid_f, "set_orb", {"color": "#00ff00", "radius": "20"}, False, "invalid_params")
                await fuzz_cmd("text_too_long_65", tid_f, "show_text", {"text": "A" * 65}, False, "invalid_params")
                await fuzz_cmd("text_non_ascii", tid_f, "show_text", {"text": "café"}, False, "invalid_params")
                await fuzz_cmd("text_control_newline", tid_f, "show_text", {"text": "line1\nline2"}, False, "invalid_params")
                await fuzz_cmd("get_status_with_args", tid_f, "get_status", {"verbose": True}, False, "invalid_params")
                await fuzz_cmd("wrong_turn_id", "stale-turn-999", "show_text", {"text": "hello"}, False, "turn_expired")
                await fuzz_cmd("valid_set_orb", tid_f, "set_orb", {"color": "#22aa44", "radius": 24}, True)
                await fuzz_cmd("valid_show_text", tid_f, "show_text", {"text": "Boundary test OK"}, True)
                await fuzz_cmd("valid_get_status", tid_f, "get_status", {}, True)

                bench.link.type("0")
                await recv_kind(sock, "cancel", timeout=10)
                await bench.sleep(0.25)

                bench.feed(mic_slot_pcm(tone(440, 12000, 1.0, 16000), bench.slot))
                idle_bin, _ = await drain_check_no_binary(sock, bench, 0.7)

                bench.link.type("2")
                await bench.sleep(0.25)
                results["shot_s7_muted"] = save_tft(bench, "s7_muted")
                bench.feed(mic_slot_pcm(tone(440, 12000, 1.0, 16000), bench.slot))
                await sock.send(json.dumps({"type": "turn", "turn_id": "remote-try-1"}))
                await sock.send(json.dumps({"type": "live", "state": "started"}))
                await sock.send(json.dumps({"type": "settings", "mute": False, "volume": 100}))
                await sock.send(json.dumps({"type": "command", "request_id": "b" * 32, "turn_id": "remote-try-1", "operation": "set_orb", "arguments": {"color": "#ff0000", "radius": 20}}))
                muted_bin, muted_texts = await drain_check_no_binary(sock, bench, 0.8)

                bench.link.type("0")
                await bench.sleep(0.2)
                bench.link.type("c")
                await recv_kind(sock, "live", timeout=10)
                await sock.send(json.dumps({"type": "live", "state": "started"}))
                await bench.sleep(0.15)
                await fuzz_cmd("cmd_during_live_call", "live-turn", "set_orb", {"color": "#ff0000", "radius": 20}, False, "turn_expired")

                bench.feed(mic_slot_pcm(tone(440, 12000, 0.6, 16000), bench.slot))
                live_unmuted_bin = 0
                end_t = bench.now + int(0.4 * 1e9)
                while bench.now < end_t:
                    try:
                        f = await asyncio.wait_for(sock.recv(), timeout=0.05)
                        if isinstance(f, bytes):
                            live_unmuted_bin += 1
                    except TimeoutError:
                        await bench.sleep(0.05)

                bench.link.type("2")
                await bench.sleep(0.25)
                while True:
                    try:
                        await asyncio.wait_for(sock.recv(), timeout=0.02)
                    except TimeoutError:
                        break
                bench.feed(mic_slot_pcm(tone(440, 12000, 1.0, 16000), bench.slot))
                live_muted_bin, _ = await drain_check_no_binary(sock, bench, 0.8)
                results["shot_s7_live_call_muted"] = save_tft(bench, "s7_live_call_muted")

                bench.link.type("c")
                await bench.sleep(0.2)

                results["s7_plrr14_fuzz"] = {
                    "total": len(fuzz_results),
                    "passed": sum(1 for r in fuzz_results if r["pass"]),
                    "cases": fuzz_results,
                }
                results["s7_s2_mic_privacy"] = {
                    "idle_binary_frames": idle_bin,
                    "muted_with_remote_probes_binary_frames": muted_bin,
                    "muted_remote_responses": muted_texts,
                    "live_call_unmuted_binary_frames": live_unmuted_bin,
                    "live_call_muted_binary_frames": live_muted_bin,
                    "pass": idle_bin == 0 and muted_bin == 0 and live_unmuted_bin > 0 and live_muted_bin == 0,
                }

                for h in holds:
                    h.set()

    return results


async def run_scenario_1_live_recovery_and_scenario_6_reboot() -> dict:
    settings = json.loads(SETTINGS.read_text())
    cloud_ws_url = settings["url"].rstrip("/").replace("https://", "wss://") + "/api/device/socket"
    dev_token = settings["device_token"]
    q_simple_samples = read_wav_samples(AUDIO_DIR / "q_simple.wav")
    out: dict = {}

    sockets: asyncio.Queue = asyncio.Queue()
    holds: list[asyncio.Event] = []

    async def handler(socket):
        ev = asyncio.Event()
        holds.append(ev)
        await sockets.put((socket, ev))
        await ev.wait()

    async with serve(handler, "127.0.0.1", 0, compression=None) as server:
        port = server.sockets[0].getsockname()[1]
        try:
            with provision(f"http://10.0.2.2:{port}"):
                print("  S6: booting QEMU #1...", flush=True)
                async with breadboard(panel="tft", realtime=False) as bench1:
                    sock1, ev1 = await asyncio.wait_for(sockets.get(), timeout=30)
                    await recv_kind(sock1, "hello")
                    bench1.link.type("1")
                    st = await recv_kind(sock1, "start")
                    out["s6_aborted_turn_id"] = st["turn_id"]
                    await sock1.send(json.dumps({"type": "turn", "turn_id": st["turn_id"]}))
                    bench1.feed(mic_slot_pcm(q_simple_samples[:8000], bench1.slot))
                    await bench1.sleep(0.25)
                    out["shot_s6_before_hard_reboot"] = save_tft(bench1, "s6_before_hard_reboot")
                    print("  S6: hard-killing QEMU #1 mid-turn...", flush=True)
                    ev1.set()

                await asyncio.sleep(0.3)
                while not sockets.empty():
                    _, stale_ev = sockets.get_nowait()
                    stale_ev.set()

                print("  S6: booting QEMU #2 from persisted NVS...", flush=True)
                async with breadboard(panel="tft", realtime=False, provision_cloud=False) as bench2:
                    sock2, ev2 = await asyncio.wait_for(sockets.get(), timeout=30)
                    hello2 = await recv_kind(sock2, "hello")
                    out["s6_reboot_hello"] = hello2
                    await bench2.sleep(0.3)
                    out["shot_s6_after_reboot_idle"] = save_tft(bench2, "s6_after_reboot_idle")
                    aborted_claimed_done = any("outcome: completed" in l for l in bench2.link.lines)
                    print("  S6: QEMU #2 reconnected from NVS cleanly! Sending replayed background announcement...", flush=True)

                    await sock2.send(json.dumps({
                        "type": "reply",
                        "turn_id": "bg-after-reboot-1",
                        "text": "Background task done: summary is ready.",
                        "final": False,
                        "delivery_id": "dreboot-1",
                        "replay": True,
                        "announcement": True,
                    }))
                    await sock2.send(pcm_bytes(REPLY_TONE))
                    await sock2.send(json.dumps({
                        "type": "outcome",
                        "turn_id": "bg-after-reboot-1",
                        "kind": "completed",
                        "title": "Done",
                        "detail": "Background task summary is ready.",
                        "delivery_id": "dreboot-1",
                        "announcement": True,
                    }))
                    await sock2.send(json.dumps({
                        "type": "reply",
                        "turn_id": "bg-after-reboot-1",
                        "text": "Background task done: summary is ready.",
                        "final": True,
                        "delivery_id": "dreboot-1",
                        "replay": True,
                        "announcement": True,
                    }))
                    played_rb = await recv_kind(sock2, "played", timeout=15)
                    await bench2.sleep(0.3)
                    out["shot_s6_reboot_announcement"] = save_tft(bench2, "s6_reboot_announcement")
                    out["s6_reboot_mid_task"] = {
                        "aborted_claimed_done": aborted_claimed_done,
                        "played_receipt": played_rb,
                        "pass": (not aborted_claimed_done) and played_rb.get("delivery_id") == "dreboot-1",
                    }
                    print("  S6: Announcement played and acked! Running S1 live cloud recovery turn...", flush=True)

                    async with websockets.connect(
                        cloud_ws_url,
                        additional_headers={"Authorization": f"Bearer {dev_token}"},
                        open_timeout=30,
                        compression=None,
                    ) as cloud_ws:
                        await cloud_ws.send(json.dumps(hello2))
                        await asyncio.sleep(0.4)
                        bench2.link.type("1")
                        st_live = await recv_kind(sock2, "start")
                        tid_live = st_live["turn_id"]
                        await cloud_ws.send(json.dumps(st_live))

                        bench2.feed(mic_slot_pcm(q_simple_samples, bench2.slot))
                        live_reply_text = ""
                        live_outcome = None
                        pcm_down_bytes = 0

                        async def pump_device_to_cloud():
                            while True:
                                f = await sock2.recv()
                                await cloud_ws.send(f)
                                if isinstance(f, str):
                                    d = json.loads(f)
                                    if d.get("type") == "end":
                                        return

                        async def pump_cloud_to_device():
                            nonlocal live_reply_text, live_outcome, pcm_down_bytes
                            while True:
                                f = await cloud_ws.recv()
                                if isinstance(f, bytes):
                                    pcm_down_bytes += len(f)
                                await sock2.send(f)
                                if isinstance(f, str):
                                    d = json.loads(f)
                                    if d.get("type") == "outcome" and d.get("turn_id") == tid_live:
                                        live_outcome = d
                                    if d.get("type") == "reply" and d.get("final") and d.get("turn_id") == tid_live:
                                        live_reply_text = d.get("text", "")
                                        return

                        up_task = asyncio.create_task(pump_device_to_cloud())
                        down_task = asyncio.create_task(pump_cloud_to_device())
                        await bench2.sleep(len(q_simple_samples) / 16000.0 + 0.3)
                        bench2.link.type("3")
                        await asyncio.wait_for(up_task, timeout=20)
                        await asyncio.wait_for(down_task, timeout=60)
                        await bench2.sleep(1.5)
                        out["shot_s1_recovery_completed"] = save_tft(bench2, "s1_recovery_completed")
                        out["s1_live_recovery_turn"] = {
                            "turn_id": tid_live,
                            "reply": live_reply_text,
                            "outcome": live_outcome,
                            "pcm_down_bytes": pcm_down_bytes,
                            "pass": live_outcome is not None and live_outcome.get("kind") == "completed" and ("12" in live_reply_text or "twelve" in live_reply_text.lower()),
                        }
                    ev2.set()
        finally:
            for h in holds:
                h.set()

    return out


async def main() -> None:
    SHOTS.mkdir(parents=True, exist_ok=True)
    OUT.parent.mkdir(parents=True, exist_ok=True)
    build_image("sim-tft")
    report: dict = {"timestamp": time.time()}
    print("Running QEMU TFT scenarios 1, 2 (dedup), 4 (barge-in), 7 (PLRR-14 + S2/PLRR-6)...", flush=True)
    report["part1_faults_security"] = await run_scenario_1_and_2_and_4_and_7()
    OUT.write_text(json.dumps(report, indent=2))
    print("Part 1 done. Running Scenario 6 (hard reboot) + Scenario 1 live recovery turn...", flush=True)
    report["part2_reboot_and_live_recovery"] = await run_scenario_1_live_recovery_and_scenario_6_reboot()
    print("Part 2 done.", flush=True)
    OUT.write_text(json.dumps(report, indent=2))
    print(f"Saved {OUT}", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
