import asyncio
import json
import os
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from unittest.mock import patch

import uvicorn
from check_cloud_link import line
from slate.app import app
from slate.breadboard import breadboard, build_image


class QuietAgent:
    timings: dict = {}
    last_run: dict = {}

    async def run(self, message, progress, *, device_context):
        return "Hello from Slate."

    async def close(self):
        pass


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def http_request(
    url: str,
    method: str = "GET",
    body: dict | None = None,
    headers: dict[str, str] | None = None,
    follow_redirects: bool = True,
) -> tuple[int, dict[str, str], bytes]:
    data = json.dumps(body).encode() if body is not None else None
    req_headers = dict(headers or {})
    if data is not None:
        req_headers.setdefault("Content-Type", "application/json")
    request = urllib.request.Request(url, data=data, method=method, headers=req_headers)

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, hdrs, newurl):
            return None

    opener = (
        urllib.request.build_opener()
        if follow_redirects
        else urllib.request.build_opener(NoRedirect())
    )
    try:
        with opener.open(request, timeout=15) as response:
            return (
                response.status,
                {k.lower(): v for k, v in response.headers.items()},
                response.read(),
            )
    except urllib.error.HTTPError as error:
        return (
            error.code,
            {k.lower(): v for k, v in error.headers.items()},
            error.read(),
        )


async def request_async(
    url: str,
    method: str = "GET",
    body: dict | None = None,
    headers: dict[str, str] | None = None,
    follow_redirects: bool = True,
) -> tuple[int, dict[str, str], bytes]:
    return await asyncio.to_thread(
        http_request, url, method, body, headers, follow_redirects
    )


async def wait_for_status(
    portal_url: str, wanted: set[str], seconds: float = 30.0
) -> dict:
    deadline = time.monotonic() + seconds
    last: dict = {}
    while time.monotonic() < deadline:
        code, _, raw = await request_async(f"{portal_url}/api/status")
        if code == 200:
            last = json.loads(raw.decode())
            if last.get("state") in wanted:
                return last
        await asyncio.sleep(0.35)
    raise AssertionError(f"Portal status stayed at {last!r}, expected one of {wanted}")


async def run() -> None:
    server_port = free_port()
    portal_port = free_port()
    server_url = f"http://127.0.0.1:{server_port}"
    qemu_origin = f"http://10.0.2.2:{server_port}"
    portal_url = f"http://127.0.0.1:{portal_port}"

    with (
        patch.dict(
            os.environ,
            {
                "SLATE_DEVICES": "memory",
                "SLATE_PUBLIC_URL": "",
                "SLATE_DEVICE_TOKEN": "",
            },
        ),
        patch("slate.voice.session.speech_backends", return_value={}),
        patch("slate.voice.session.create_agent", return_value=QuietAgent()),
    ):
        config = uvicorn.Config(
            app, host="127.0.0.1", port=server_port, log_level="warning"
        )
        server = uvicorn.Server(config)
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 15
            while not server.started:
                if time.monotonic() > deadline:
                    raise TimeoutError("Local Slate server did not start")
                await asyncio.sleep(0.05)

            invite = await app.state.devices.invite()
            status, headers, _ = await request_async(
                f"{server_url}/api/owner/session",
                method="POST",
                body={"invite": invite},
                headers={"X-Slate-Request": "1"},
            )
            assert status == 204, status
            cookie = headers["set-cookie"].split(";", 1)[0]
            owner_headers = {"Cookie": cookie, "X-Slate-Request": "1"}

            async def new_claim() -> dict:
                status, _, raw = await request_async(
                    f"{server_url}/api/devices/claims",
                    method="POST",
                    headers=owner_headers,
                )
                assert status == 200, (status, raw)
                return json.loads(raw)

            claim = await new_claim()
            claim_id, claim_code = claim["id"], claim["code"]
            bundle = f"{qemu_origin}#{claim_code}"

            async with breadboard(
                realtime=True,
                provision_cloud=False,
                portal_port=portal_port,
            ) as bench:
                bench.link.send(b"!portal\n")
                await bench.link.wait_for("slate.portal: setup portal listening", 30)
                await asyncio.sleep(0.5)

                code, hdrs, _ = await request_async(
                    f"{portal_url}/hotspot-detect.html", follow_redirects=False
                )
                assert code == 302, (code, hdrs)

                code, _, _ = await request_async(
                    f"{portal_url}/api/info", headers={"Host": "evil.example"}
                )
                assert code == 403, code

                code, _, html = await request_async(f"{portal_url}/")
                assert (
                    code == 200
                    and b"Slate" in html
                    and b"Use your phone" in html
                    and b"Work or school" in html
                ), code

                code, _, raw = await request_async(f"{portal_url}/api/info")
                assert code == 200, (code, raw)
                info = json.loads(raw.decode())
                assert info["linked"] is False, info
                assert len(info["hardware_id"]) == 12, info

                code, _, raw = await request_async(f"{portal_url}/api/scan")
                assert code == 200, (code, raw)
                scanned = json.loads(raw.decode())["networks"]
                names = [net["name"] for net in scanned]
                assert "Home" in names and "eduroam" in names, names

                code, _, raw = await request_async(
                    f"{portal_url}/api/join",
                    method="POST",
                    body={"ssid": "Home", "password": "wrong password"},
                )
                assert code == 202, (code, raw)
                wrong = await wait_for_status(portal_url, {"error_join"})
                assert wrong["detail"] == "wrong_password", wrong

                code, _, raw = await request_async(
                    f"{portal_url}/api/join",
                    method="POST",
                    body={"ssid": "Cafe Guest", "password": ""},
                )
                assert code == 202, (code, raw)
                portal_err = await wait_for_status(portal_url, {"error_portal"})
                assert portal_err["state"] == "error_portal", portal_err

                code, _, raw = await request_async(
                    f"{portal_url}/api/join",
                    method="POST",
                    body={
                        "ssid": "Home",
                        "password": "correct horse",
                        "bundle": bundle,
                    },
                )
                assert code == 202, (code, raw)

                async def delayed_status(expected: str, claim_status: int) -> None:
                    await line(bench.link, f"(status {claim_status})", 30)
                    await bench.sleep(1.25)
                    code, _, raw = await request_async(f"{portal_url}/api/status")
                    assert code == 200 and json.loads(raw)["state"] == expected, (
                        code,
                        raw,
                    )
                    await bench.link.wait_for("slate.setup: done", 6)

                await delayed_status("done", 200)

                deadline = time.monotonic() + 30
                claimed = None
                while time.monotonic() < deadline:
                    code, _, raw = await request_async(
                        f"{server_url}/api/devices/claims/{claim_id}",
                        headers={"Cookie": cookie},
                    )
                    assert code == 200, code
                    claimed = json.loads(raw.decode())
                    if (
                        claimed.get("status") == "claimed"
                        and claimed.get("device", {}).get("online") is True
                    ):
                        break
                    await asyncio.sleep(0.3)
                assert claimed and claimed["status"] == "claimed", claimed
                assert claimed["device"]["online"] is True, claimed
                assert claimed["device"]["hardware_id"] == info["hardware_id"], claimed

                replay_code, _, _ = await request_async(
                    f"{server_url}/api/devices/claim",
                    method="POST",
                    body={
                        "code": claim_code,
                        "verifier": "0" * 64,
                        "hardware_id": "aabbccddeeff",
                        "name": "Slate-FAKE",
                    },
                )
                assert replay_code == 410, replay_code

                replacement = await new_claim()
                bench.link.send(b"!portal\n")
                await bench.link.wait_for("slate.portal: setup portal listening", 30)
                code, _, raw = await request_async(
                    f"{portal_url}/api/join",
                    method="POST",
                    body={
                        "ssid": "Home",
                        "password": "correct horse",
                        "bundle": f"{qemu_origin}#{replacement['code']}",
                    },
                )
                assert code == 202, (code, raw)
                await delayed_status("needs_replace", 202)

                serial_text = "\n".join(bench.link.lines)
                assert "correct horse" not in serial_text
                assert replacement["code"] not in serial_text
                assert claim_code not in serial_text
                print(
                    f"portal check ok: device={claimed['device']['id']} "
                    f"hardware={info['hardware_id']} networks={len(names)} "
                    "done and needs_replace visible after 1.25 s"
                )
        finally:
            server.should_exit = True
            thread.join(timeout=5)


def main() -> int:
    build_image("sim")
    asyncio.run(run())
    return 0


if __name__ == "__main__":
    sys.exit(main())
