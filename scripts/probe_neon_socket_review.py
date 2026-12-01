import asyncio
import base64
import gc
import hashlib
import json
import logging
import os
import secrets
import socket
import statistics
import struct
import threading
import time
import tracemalloc
import uuid

import aiohttp
import httpx
import uvicorn
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from modal._runtime import asgi, execution_context
from slate import relay
from slate.app import app as slate_app

logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
ORIGINAL = asgi._proxy_websocket_request


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def verifier(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def ws_frame(opcode: int, payload: bytes) -> bytes:
    size = len(payload)
    if size < 126:
        header = bytes([0x80 | opcode, size])
    elif size < 65536:
        header = struct.pack("!BBH", 0x80 | opcode, 126, size)
    else:
        header = struct.pack("!BBQ", 0x80 | opcode, 127, size)
    return header + payload


def start_uvicorn(app: FastAPI) -> tuple[uvicorn.Server, threading.Thread, int]:
    port = free_port()
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host="127.0.0.1",
            port=port,
            log_level="error",
            ws_per_message_deflate=False,
        )
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        if time.monotonic() > deadline:
            raise RuntimeError("uvicorn did not start")
        time.sleep(0.02)
    return server, thread, port


async def start_proxy(port: int):
    proxy = asgi.web_server_proxy("127.0.0.1", port)
    state: dict = {}
    lin: asyncio.Queue = asyncio.Queue()
    lout: asyncio.Queue = asyncio.Queue()
    ltask = asyncio.create_task(
        proxy({"type": "lifespan", "state": state}, lin.get, lout.put)
    )
    await lin.put({"type": "lifespan.startup"})
    assert (await lout.get())["type"] == "lifespan.startup.complete"
    return proxy, state, lin, ltask


async def stop_proxy(lin: asyncio.Queue, ltask: asyncio.Task) -> None:
    await lin.put({"type": "lifespan.shutdown"})
    await asyncio.wait_for(ltask, 5)


async def open_ws(proxy, state, port: int, path: str, headers, subprotocols=None):
    inbox: asyncio.Queue = asyncio.Queue()
    outq: asyncio.Queue = asyncio.Queue()
    scope = {
        "type": "websocket",
        "path": path,
        "query_string": b"",
        "headers": [(b"host", f"127.0.0.1:{port}".encode())] + headers,
        "subprotocols": subprotocols or [],
        "state": dict(state),
    }
    await inbox.put({"type": "websocket.connect"})
    task = asyncio.create_task(proxy(scope, inbox.get, outq.put))
    return inbox, outq, task


async def probe_idempotent_relink_and_toctou(port: int) -> None:
    relay.install()
    proxy, state, lin, ltask = await start_proxy(port)
    try:
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port}", timeout=10
        ) as client:
            invite = await client.post(
                "/api/owner/invites",
                headers={"Authorization": "Bearer test-owner-key"},
            )
            invite.raise_for_status()
            code = invite.json()["link"].split("#invite=", 1)[1]
            signed = await client.post(
                "/api/owner/session",
                json={"invite": code},
                headers={"X-Slate-Request": "1"},
            )
            signed.raise_for_status()

            hw = secrets.token_hex(6)
            t1 = secrets.token_urlsafe(32)
            created = await client.post(
                "/api/devices",
                json={
                    "verifier": verifier(t1),
                    "hardware_id": hw,
                    "name": "Desk",
                    "replace": False,
                },
                headers={"X-Slate-Request": "1"},
            )
            created.raise_for_status()
            dev_id = created.json()["id"]

            claim = await client.post(
                "/api/devices/claims", headers={"X-Slate-Request": "1"}
            )
            claim_id, claim_code = claim.json()["id"], claim.json()["code"]
            t2 = secrets.token_urlsafe(32)
            redeemed = await client.post(
                "/api/devices/claim",
                json={
                    "code": claim_code,
                    "verifier": verifier(t2),
                    "hardware_id": hw,
                    "name": "Desk",
                },
            )
            assert redeemed.status_code == 202

            confirmed = await client.post(
                f"/api/devices/claims/{claim_id}/confirm",
                headers={"X-Slate-Request": "1"},
            )
            confirmed.raise_for_status()

            inbox, outq, task = await open_ws(
                proxy,
                state,
                port,
                "/api/device/socket",
                [(b"authorization", f"Bearer {t2}".encode())],
            )
            assert (await asyncio.wait_for(outq.get(), 5))["type"] == "websocket.accept"
            await inbox.put(
                {
                    "type": "websocket.receive",
                    "text": json.dumps(
                        {
                            "type": "hello",
                            "rate": 16000,
                            "codec": "pcm",
                            "mcu": "esp32s3",
                        }
                    ),
                }
            )
            await asyncio.sleep(0.2)
            assert slate_app.state.voice.current.device_id == dev_id

            retry1 = await client.post(
                f"/api/devices/claims/{claim_id}/confirm",
                headers={"X-Slate-Request": "1"},
            )
            msgs1 = []
            while True:
                msg = await asyncio.wait_for(outq.get(), 5)
                msgs1.append(msg)
                if msg["type"] == "websocket.close":
                    break
            await inbox.put({"type": "websocket.disconnect", "code": 1000})
            await asyncio.wait_for(task, 5)
            print(
                f"FINDING1_CONFIRM_RETRY: http={retry1.status_code} close={msgs1[-1]}"
            )

            t3 = secrets.token_urlsafe(32)
            replaced = await client.post(
                "/api/devices",
                json={
                    "verifier": verifier(t3),
                    "hardware_id": hw,
                    "name": "Desk",
                    "replace": True,
                },
                headers={"X-Slate-Request": "1"},
            )
            replaced.raise_for_status()

            inbox, outq, task = await open_ws(
                proxy,
                state,
                port,
                "/api/device/socket",
                [(b"authorization", f"Bearer {t3}".encode())],
            )
            assert (await asyncio.wait_for(outq.get(), 5))["type"] == "websocket.accept"
            await inbox.put(
                {
                    "type": "websocket.receive",
                    "text": json.dumps(
                        {
                            "type": "hello",
                            "rate": 16000,
                            "codec": "pcm",
                            "mcu": "esp32s3",
                        }
                    ),
                }
            )
            await asyncio.sleep(0.2)
            assert slate_app.state.voice.current.device_id == dev_id

            retry2 = await client.post(
                "/api/devices",
                json={
                    "verifier": verifier(t3),
                    "hardware_id": hw,
                    "name": "Desk",
                    "replace": True,
                },
                headers={"X-Slate-Request": "1"},
            )
            msgs2 = []
            while True:
                msg = await asyncio.wait_for(outq.get(), 5)
                msgs2.append(msg)
                if msg["type"] == "websocket.close":
                    break
            await inbox.put({"type": "websocket.disconnect", "code": 1000})
            await asyncio.wait_for(task, 5)
            print(
                f"FINDING1_REGISTER_RETRY: http={retry2.status_code} close={msgs2[-1]}"
            )

            hw2 = secrets.token_hex(6)
            t4 = secrets.token_urlsafe(32)
            created2 = await client.post(
                "/api/devices",
                json={
                    "verifier": verifier(t4),
                    "hardware_id": hw2,
                    "name": "Race",
                    "replace": False,
                },
                headers={"X-Slate-Request": "1"},
            )
            dev2_id = created2.json()["id"]
            inbox, outq, task = await open_ws(
                proxy,
                state,
                port,
                "/api/device/socket",
                [(b"authorization", f"Bearer {t4}".encode())],
            )
            assert (await asyncio.wait_for(outq.get(), 5))["type"] == "websocket.accept"
            deleted = await client.delete(
                f"/api/devices/{dev2_id}", headers={"X-Slate-Request": "1"}
            )
            assert deleted.status_code == 204
            await inbox.put(
                {
                    "type": "websocket.receive",
                    "text": json.dumps(
                        {
                            "type": "hello",
                            "rate": 16000,
                            "codec": "pcm",
                            "mcu": "esp32s3",
                        }
                    ),
                }
            )
            await asyncio.sleep(0.4)
            cur = slate_app.state.voice.current
            print(
                f"FINDING4_DELETE_BEFORE_HELLO: task_done={task.done()} "
                f"admitted_device_id={cur.device_id if cur else None} "
                f"closed={cur.closed if cur else None}"
            )
            await inbox.put({"type": "websocket.disconnect", "code": 1000})
            await asyncio.wait_for(task, 5)
    finally:
        await stop_proxy(lin, ltask)


async def probe_backpressure_rst_drops_revoked() -> None:
    relay.install()

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        req = await reader.readuntil(b"\r\n\r\n")
        key = next(
            line.split(":", 1)[1].strip()
            for line in req.decode().split("\r\n")
            if line.lower().startswith("sec-websocket-key:")
        )
        accept = base64.b64encode(
            hashlib.sha1(
                (key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()
            ).digest()
        ).decode()
        writer.write(
            (
                "HTTP/1.1 101 Switching Protocols\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
            ).encode()
        )
        await writer.drain()
        writer.transport.pause_reading()
        await asyncio.sleep(0.15)
        for _ in range(10):
            writer.write(ws_frame(0x2, b"\x01" * 1024))
        writer.write(ws_frame(0x1, b'{"type": "revoked"}'))
        writer.write(ws_frame(0x8, struct.pack("!H", 4401) + b"Device removed"))
        await writer.drain()
        await asyncio.sleep(0.05)
        writer.close()

    port = free_port()
    server = await asyncio.start_server(handle, "127.0.0.1", port)
    proxy, state, lin, ltask = await start_proxy(port)
    try:
        inbox: asyncio.Queue = asyncio.Queue()
        outq: asyncio.Queue = asyncio.Queue(1)
        received = []
        scope = {
            "type": "websocket",
            "path": "/api/device/socket",
            "query_string": b"",
            "headers": [(b"host", f"127.0.0.1:{port}".encode())],
            "subprotocols": [],
            "state": dict(state),
        }

        async def consume():
            while True:
                msg = await outq.get()
                received.append(msg)
                if msg["type"] == "websocket.close":
                    return
                await asyncio.sleep(0.05)

        await inbox.put({"type": "websocket.connect"})
        for _ in range(200):
            await inbox.put({"type": "websocket.receive", "bytes": b"\x00" * 65536})
        consumer = asyncio.create_task(consume())
        call = asyncio.create_task(proxy(scope, inbox.get, outq.put))
        await asyncio.wait_for(call, 15)
        await asyncio.sleep(0.1)
        consumer.cancel()
        has_revoked = any(m.get("text") == '{"type": "revoked"}' for m in received)
        has_close = any(m["type"] == "websocket.close" for m in received)
        print(
            f"FINDING2_BACKPRESSURE_RST: received_msgs={len(received)} "
            f"has_revoked={has_revoked} has_close={has_close} "
            f"last_type={received[-1]['type'] if received else None}"
        )
    finally:
        await stop_proxy(lin, ltask)
        server.close()
        await server.wait_closed()


async def probe_clean_disconnect_through_modal_wrapper() -> None:
    relay.install()
    echo = FastAPI()
    heard = {}

    @echo.websocket("/ws/{run}")
    async def ws_ep(ws: WebSocket, run: str):
        await ws.accept()
        try:
            while True:
                msg = await ws.receive()
                if msg["type"] == "websocket.disconnect":
                    heard[run] = msg.get("code")
                    return
        except WebSocketDisconnect as err:
            heard[run] = err.code

    srv, thread, port = start_uvicorn(echo)
    orig_close = aiohttp.ClientWebSocketResponse.close
    cancelled_in_close = 0

    async def spy_close(self, *args, **kwargs):
        nonlocal cancelled_in_close
        try:
            return await orig_close(self, *args, **kwargs)
        except asyncio.CancelledError:
            cancelled_in_close += 1
            raise

    aiohttp.ClientWebSocketResponse.close = spy_close
    try:

        class FakeIO:
            def __init__(self, msgs):
                self._msgs = msgs

            class _Get:
                def __init__(self, msgs):
                    self._msgs = msgs

                async def aio(self, fcid, tok):
                    for delay, msg in self._msgs:
                        if delay:
                            await asyncio.sleep(delay)
                        yield msg

            @property
            def get_data_in(self):
                return self._Get(self._msgs)

        yielded_samples = []
        for code in (1000, 1001, 4000):
            run = uuid.uuid4().hex
            proxy = asgi.web_server_proxy("127.0.0.1", port)
            io = FakeIO(
                [
                    (0.0, {"type": "websocket.connect"}),
                    (0.05, {"type": "websocket.receive", "text": "hello"}),
                    (0.1, {"type": "websocket.disconnect", "code": code}),
                ]
            )
            fn, lm = asgi.asgi_app_wrapper(proxy, io)
            bg = asyncio.create_task(lm.background_task())
            await lm.lifespan_startup()
            tok1 = execution_context._current_function_call_id.set("fc-test")
            tok2 = execution_context._current_attempt_token.set("att-test")
            yielded = []
            try:
                scope = {
                    "type": "websocket",
                    "path": f"/ws/{run}",
                    "query_string": b"",
                    "headers": [(b"host", f"127.0.0.1:{port}".encode())],
                    "subprotocols": [],
                }
                async for msg in fn(scope):
                    yielded.append(msg)
            finally:
                execution_context._current_function_call_id.reset(tok1)
                execution_context._current_attempt_token.reset(tok2)
            await lm.lifespan_shutdown()
            await bg
            yielded_samples.append((code, yielded, heard.get(run)))

        print(
            f"FINDING3_CLEAN_DISCONNECT: cancelled_in_close={cancelled_in_close}/3 "
            f"samples={yielded_samples}"
        )
    finally:
        aiohttp.ClientWebSocketResponse.close = orig_close
        srv.should_exit = True
        thread.join(5)


async def probe_monkeypatch_silent_failure() -> None:
    saved = asgi._proxy_websocket_request
    try:

        async def renamed_params(client, scope, receive, send):
            return None

        asgi._proxy_websocket_request = renamed_params
        installed = relay.install()
        print(
            f"FINDING5_MONKEYPATCH_MISMATCH: install_returned={installed} "
            f"still_unpatched={asgi._proxy_websocket_request is renamed_params}"
        )
    finally:
        asgi._proxy_websocket_request = saved

    proxy_fn = asgi.web_server_proxy("127.0.0.1", 8000)
    uses_global = "_proxy_websocket_request" in proxy_fn.__code__.co_names
    print(f"FINDING5_GLOBAL_REF: web_server_proxy_calls_global={uses_global}")


async def probe_audio_bench_and_leaks() -> None:
    echo = FastAPI()

    @echo.websocket("/audio")
    async def audio(ws: WebSocket):
        await ws.accept()
        try:
            while True:
                msg = await ws.receive()
                if msg["type"] == "websocket.disconnect":
                    return
                if msg.get("bytes") is not None:
                    await ws.send_bytes(msg["bytes"])
        except WebSocketDisconnect:
            return

    @echo.websocket("/refuse")
    async def refuse(ws: WebSocket):
        await ws.close(4403, "nope")

    srv, thread, port = start_uvicorn(echo)
    try:
        for label, use_new in (("ORIGINAL", False), ("NEW_RELAY", True)):
            if use_new:
                relay.install()
            else:
                asgi._proxy_websocket_request = ORIGINAL
            proxy, state, lin, ltask = await start_proxy(port)
            inbox, outq, task = await open_ws(proxy, state, port, "/audio", [])
            assert (await asyncio.wait_for(outq.get(), 5))["type"] == "websocket.accept"
            rtts = []
            for seq in range(500):
                payload = struct.pack("!I", seq) + b"\xaa" * 636
                t0 = time.perf_counter()
                await inbox.put({"type": "websocket.receive", "bytes": payload})
                got = await asyncio.wait_for(outq.get(), 5)
                rtts.append((time.perf_counter() - t0) * 1000)
                assert got["bytes"] == payload
            await inbox.put({"type": "websocket.disconnect", "code": 1000})
            await asyncio.wait_for(task, 5)
            await stop_proxy(lin, ltask)
            print(
                f"BENCH_{label}: n=500 p50={statistics.median(rtts):.3f}ms "
                f"p95={sorted(rtts)[475]:.3f}ms p99={sorted(rtts)[495]:.3f}ms"
            )

        relay.install()
        proxy, state, lin, ltask = await start_proxy(port)
        gc.collect()
        await asyncio.sleep(0.05)
        fds_before = len(os.listdir("/dev/fd"))
        tasks_before = len(asyncio.all_tasks())
        tracemalloc.start()
        snap1 = tracemalloc.take_snapshot()
        for i in range(30):
            inbox, outq, task = await open_ws(proxy, state, port, "/audio", [])
            await asyncio.wait_for(outq.get(), 5)
            for _ in range(10):
                await inbox.put({"type": "websocket.receive", "bytes": b"\x00" * 640})
            if i % 3 == 0:
                task.cancel()
                try:
                    await asyncio.wait_for(task, 5)
                except asyncio.CancelledError:
                    pass
            else:
                await inbox.put({"type": "websocket.disconnect", "code": 1000})
                await asyncio.wait_for(task, 5)
            inbox2, outq2, t2 = await open_ws(proxy, state, port, "/refuse", [])
            await asyncio.wait_for(t2, 5)
            assert (await asyncio.wait_for(outq2.get(), 5))["type"] == "websocket.close"
        gc.collect()
        await asyncio.sleep(0.2)
        fds_after = len(os.listdir("/dev/fd"))
        tasks_after = len(asyncio.all_tasks())
        diff_kb = (
            sum(
                s.size_diff
                for s in tracemalloc.take_snapshot().compare_to(snap1, "lineno")
            )
            / 1024
        )
        tracemalloc.stop()
        await stop_proxy(lin, ltask)
        print(
            f"LEAKS_30_CYCLES: fds={fds_before}->{fds_after} "
            f"tasks={tasks_before}->{tasks_after} mem_diff={diff_kb:.1f}KB"
        )
    finally:
        srv.should_exit = True
        thread.join(5)


async def main() -> None:
    srv, thread, port = start_uvicorn(slate_app)
    try:
        await probe_idempotent_relink_and_toctou(port)
    finally:
        srv.should_exit = True
        thread.join(5)
    await probe_backpressure_rst_drops_revoked()
    await probe_clean_disconnect_through_modal_wrapper()
    await probe_monkeypatch_silent_failure()
    await probe_audio_bench_and_leaks()


if __name__ == "__main__":
    asyncio.run(main())
