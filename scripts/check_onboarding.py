import asyncio
import hashlib
import json
import re
import subprocess
import sys
import tempfile
from http import HTTPStatus
from pathlib import Path

from check_cloud_link import line, receive
from slate import setup_protocol as protocol
from slate.bluetooth import COMMAND, STATUS
from slate.breadboard import breadboard, build_image
from slate.pio import core_folder
from websockets.asyncio.server import serve

IPHONE = "Sudarshan’s iPhone".encode()
PASSWORD = b"correct horse"
IDENTITY = b"pete@purdue.edu"
EXPECTED_SCAN = [
    "net -48 wpa2 6 " + protocol.encode(b"Home"),
    "net -55 wpa2 11 " + protocol.encode(IPHONE),
    "net -60 enterprise 1 " + protocol.encode(b"eduroam"),
    "net -70 open 6 " + protocol.encode(b"Cafe Guest"),
    "net -88 wpa2 3 " + protocol.encode(b"Far Away"),
    "scan end 5",
]


class Phone:
    """The web app's side of the setup stream over the simulated phone."""

    def __init__(self, bench, mtu: int):
        self.bench = bench
        self.phone = bench.bluetooth
        self.mtu = mtu
        self.stream = protocol.ReplyStream()
        self.lines: list[str] = []
        self.chunks = 0
        self.handles = {}

    async def open(self) -> None:
        bench = self.bench
        async with bench.timeout(30):
            while not self.phone.advertising:
                await bench.sleep(0.01)
        seen = len(bench.link.lines)
        self.phone.connect()
        await line(bench.link, "slate.ble: connected")
        self.handles = await self.phone.discover()

        async def passkey() -> int:
            async with bench.timeout(10):
                while True:
                    for entry in bench.link.lines[seen:]:
                        if entry.startswith("slate.ble: passkey "):
                            return int(entry.rsplit(" ", 1)[1])
                    await bench.sleep(0.01)

        await self.phone.pair(passkey)
        assert await self.phone.exchange_mtu(self.mtu) == min(self.mtu, 256)
        await self.phone.subscribe(self.handles[STATUS])
        self.stream = protocol.ReplyStream()
        self.lines = []

    async def send(self, text: str | bytes) -> None:
        data = (text.encode() if isinstance(text, str) else text) + b"\n"
        size = min(180, self.phone.mtu - 3)
        for offset in range(0, len(data), size):
            await self.phone.write(self.handles[COMMAND], data[offset : offset + size])

    async def reply(self, predicate, seconds: float = 60) -> str:
        start = len(self.lines)
        async with self.bench.timeout(seconds):
            while True:
                for entry in self.lines[start:]:
                    if predicate(entry):
                        return entry
                start = len(self.lines)
                handle, value = await self.phone.notifications.get()
                assert handle == self.handles[STATUS]
                assert len(value) <= self.phone.mtu - 3, (len(value), self.phone.mtu)
                self.chunks += 1
                self.lines += [
                    entry
                    for entry in self.stream.feed(value)
                    if not entry.startswith(("net up ", "net down"))
                ]

    async def finished(self, replies: list[str]) -> None:
        if "done" not in replies:
            await self.reply(lambda entry: entry == "done")

    async def ask(
        self, text: str | bytes, *ends: str, seconds: float = 60
    ) -> list[str]:
        start = len(self.lines)
        await self.send(text)
        await self.reply(lambda entry: entry.startswith(ends), seconds)
        return self.lines[start:]


def health(connection, request):
    if request.path == "/api/health":
        return connection.respond(HTTPStatus.NO_CONTENT, "")
    return None


def verifier(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


async def logged_after(bench, start: int, text: str, seconds: float = 30) -> str:
    async with bench.timeout(seconds):
        while True:
            for entry in bench.link.lines[start:]:
                if text in entry:
                    return entry
            await bench.sleep(0.05)


async def device_socket(sockets: asyncio.Queue, seconds: float = 90):
    async with asyncio.timeout(seconds):
        socket, token = await sockets.get()
        hello = await receive(socket, "hello")
    return socket, token, hello


async def run(mtu: int, final: bytes, idle_close: bool) -> dict:
    sockets: asyncio.Queue = asyncio.Queue()
    release = asyncio.Event()

    async def handler(socket):
        authorization = socket.request.headers.get("Authorization", "")
        await sockets.put((socket, authorization.removeprefix("Bearer ")))
        await release.wait()

    secrets = [PASSWORD, b"wrong horse", b"purdue", IDENTITY]
    async with serve(
        handler, "127.0.0.1", 0, compression=None, process_request=health
    ) as server:
        port = server.sockets[0].getsockname()[1]
        try:
            async with breadboard(provision_cloud=False) as bench:
                await line(bench.link, "slate.ble: advertising")
                bench.link.send(b"!")
                for _ in range(12):
                    bench.link.send(b"x" * 64)
                    await bench.sleep(0.025)
                bench.link.send(b"\n")
                await bench.link.wait_for("slate.setup: error length")
                bench.link.send(b"!hello\n")
                await bench.link.wait_for("slate.setup: hello v=2")
                phone = Phone(bench, mtu)
                await phone.open()

                hello = protocol.parse_reply((await phone.ask("hello", "hello"))[-1])
                assert hello["kind"] == "hello", hello
                assert not hello["linked"] and not hello["up"], hello
                assert re.fullmatch(r"Slate-[0-9A-F]{4}", hello["name"]), hello
                assert hello["mac"] == "02:51:a7:e5:00:01", hello
                adv_name = phone.phone.advertising_data[2:].decode(errors="replace")
                assert hello["name"] in adv_name, (hello, adv_name)

                scan = await phone.ask("scan", "scan end", "error scan")
                assert scan == EXPECTED_SCAN, scan
                await line(bench.link, "supervision timeout 5000 ms")
                assert phone.phone.supervision_timeout_ms == 5000
                await line(bench.link, "slate.setup.screen: Looking for Wi-Fi")

                linked = protocol.parse_reply(
                    (
                        await phone.ask(
                            f"link http://10.0.2.2:{port}", "linked", "error"
                        )
                    )[-1]
                )
                assert linked["kind"] == "linked", linked
                assert linked["hardware_id"] == hello["mac"].replace(":", ""), linked
                assert (await phone.ask("link https://example.com/path", "error"))[
                    -1
                ] == "error link origin has a path"

                async def join(*fields: bytes) -> list[str]:
                    return await phone.ask(
                        protocol.join_line(*fields),
                        "online",
                        "error",
                        seconds=90,
                    )

                failures = {
                    "wrong_password": (b"Home", b"wrong horse"),
                    "not_found": (b"Nowhere", PASSWORD),
                    "weak_signal": (b"Far Away", PASSWORD),
                    "rejected": (b"eduroam", b"wrong horse", IDENTITY),
                }
                screens = {
                    "wrong_password": "Wrong Wi-Fi password",
                    "not_found": "Network not found",
                    "weak_signal": "Wi-Fi signal too weak",
                    "rejected": "Wi-Fi sign-in rejected",
                }
                timings = {}
                for reason, fields in failures.items():
                    started = bench.now
                    replies = await join(*fields)
                    assert replies == ["joining", f"error join {reason}"], replies
                    timings[reason] = (bench.now - started) / 1e9
                    await line(bench.link, f"slate.setup.screen: {screens[reason]}")
                assert all(seconds < 15 for seconds in timings.values()), timings

                long_line = "x" * (protocol.LINE_MAX + 1)
                assert (await phone.ask(long_line, "error"))[-1] == "error length"
                assert (await phone.ask("join !!", "error"))[-1] == (
                    "error invalid network name is not base64url"
                )

                portal = await join(b"Cafe Guest", b"")
                assert portal[0] == "joining" and portal[-1] == "error portal", portal
                assert portal[1].startswith("joined "), portal
                await line(bench.link, "slate.setup.screen: Joined, no internet")
                networks = await phone.ask("networks", "networks end")
                assert networks == [
                    "saved " + protocol.encode(b"Cafe Guest") + " personal",
                    "networks end 1",
                ], networks
                assert phone.phone.connected, "setup closed after a captive portal"

                seen = len(bench.link.lines)
                done = await join(final, PASSWORD)
                assert done[0] == "joining" and done[1].startswith("joined "), done
                assert done[2] == "online", done
                await phone.finished(done)
                await line(bench.link, "slate.setup.screen: Online")
                await line(bench.link, "slate.ble: stopped")
                check = next(
                    e for e in bench.link.lines[seen:] if "internet check" in e
                )
                assert f"10.0.2.2:{port}/api/health answered 204" in check, check

                socket, token, first_hello = await device_socket(sockets)
                assert verifier(token) == linked["verifier"], (
                    "bearer is not the linked token"
                )
                assert first_hello["type"] == "hello"

                await logged_after(bench, 0, "slate.cloud.link: online")
                refused_from = len(bench.link.lines)
                attempts = []
                for code in (4403, 4403, 4400, 4403):
                    closed_at = len(bench.link.lines)
                    await socket.close(code, "Unknown device token")
                    await logged_after(
                        bench,
                        closed_at,
                        "slate.cloud: the service refused this device with "
                        f"close {code}; keeping the token",
                    )
                    socket, refused_token, _ = await device_socket(sockets)
                    assert refused_token == token, "a refusal changed the token"
                    attempts.append(bench.now)
                refused_lines = bench.link.lines[refused_from:]
                assert not any("erased the device token" in e for e in refused_lines)
                assert not any(
                    "slate.cloud.link: online" in e for e in refused_lines
                ), "the link showed online while the service refused the device"
                gaps = [
                    (b - a) / 1e9 for a, b in zip(attempts, attempts[1:], strict=False)
                ]
                assert all(b > a for a, b in zip(gaps, gaps[1:], strict=False)), gaps
                assert gaps[-1] >= 6, gaps
                await logged_after(bench, refused_from, "slate.cloud.link: online")

                await socket.send(json.dumps({"type": "revoked"}))
                await socket.close(4401, "revoked")
                await line(bench.link, "slate.cloud: erased the device token", 30)
                await line(bench.link, "slate.setup.screen: Removed from account")
                await phone.open()
                again = protocol.parse_reply((await phone.ask("hello", "hello"))[-1])
                assert not again["linked"] and again["up"], again
                assert again["ssid"] == final.hex(), again
                relinked = protocol.parse_reply(
                    (await phone.ask(f"link http://10.0.2.2:{port}", "linked"))[-1]
                )
                assert relinked["verifier"] != linked["verifier"]
                relinked_from = len(bench.link.lines)
                assert (await phone.ask("finish", "done"))[-1] == "done"
                pending, pending_token, _ = await device_socket(sockets)
                assert verifier(pending_token) == relinked["verifier"]
                await pending.close(4403, "Unknown device token")
                await logged_after(
                    bench,
                    relinked_from,
                    "slate.cloud: the service refused this device with close 4403",
                )
                socket, second_token, _ = await device_socket(sockets)
                assert second_token == pending_token, "a refusal changed the token"
                assert not any(
                    "slate.cloud.link: online" in e
                    for e in bench.link.lines[relinked_from:]
                ), "a freshly linked token showed online before the service knew it"
                await logged_after(bench, relinked_from, "slate.cloud.link: online")

                await socket.send(json.dumps({"type": "setup"}))
                await line(bench.link, "slate.cloud: the service asked to open setup")
                await phone.open()
                kept = protocol.parse_reply((await phone.ask("hello", "hello"))[-1])
                assert kept["linked"] and kept["up"] and kept["ssid"] == final.hex(), (
                    kept
                )
                networks = await phone.ask("networks", "networks end")
                assert networks == [
                    "saved " + protocol.encode(final) + " personal",
                    "saved " + protocol.encode(b"Cafe Guest") + " personal",
                    "networks end 2",
                ], networks
                cafe = protocol.encode(b"Cafe Guest")
                assert (await phone.ask(f"forget {cafe}", "forgot", "error"))[-1] == (
                    f"forgot {cafe}"
                )
                assert (await phone.ask(f"forget {cafe}", "forgot", "error"))[-1] == (
                    "error forget"
                )
                enterprise = await join(b"eduroam", b"purdue", IDENTITY)
                assert enterprise[1:3] == ["joined 10.0.2.15", "online"], enterprise
                await phone.finished(enterprise)
                socket, third_token, _ = await device_socket(sockets)
                assert third_token == second_token, "setup frame changed the token"

                await socket.send(json.dumps({"type": "setup"}))
                await phone.open()
                networks = await phone.ask("networks", "networks end")
                assert networks == [
                    "saved " + protocol.encode(b"eduroam") + " enterprise",
                    "saved " + protocol.encode(final) + " personal",
                    "networks end 2",
                ], networks
                if idle_close:
                    phone.phone.disconnect()
                    await line(
                        bench.link,
                        "slate.ble: closing setup after 5 minutes without a phone",
                        330,
                    )
                    socket, idle_token, _ = await device_socket(sockets)
                    assert idle_token == second_token
                    await socket.send(json.dumps({"type": "setup"}))
                    await phone.open()
                hidden = secrets + [token.encode(), second_token.encode()]
                for secret in hidden:
                    for form in (secret.decode(), protocol.encode(secret)):
                        leaks = [entry for entry in bench.link.lines if form in entry]
                        assert not leaks, f"a secret reached serial: {leaks[:2]}"
                for hashed in (linked["verifier"], relinked["verifier"]):
                    leaks = [
                        entry
                        for entry in bench.link.lines
                        if hashed in entry
                        and not entry.startswith("slate.setup: linked ")
                    ]
                    assert not leaks, f"the token hash reached a log line: {leaks[:2]}"

                erased = await phone.ask("erase", "erased")
                assert erased[-1] == "erased", erased
                await line(bench.link, "rst:0xc (SW_CPU_RESET)", 30)
                chunks = phone.chunks
            async with breadboard(provision_cloud=False) as bench:
                await line(bench.link, "slate.ble: advertising")
                phone = Phone(bench, mtu)
                await phone.open()
                fresh = protocol.parse_reply((await phone.ask("hello", "hello"))[-1])
                assert not fresh["linked"] and not fresh["up"], fresh
                assert (await phone.ask("networks", "networks end"))[-1] == (
                    "networks end 0"
                )
                return {
                    "mtu": mtu,
                    "chunks": chunks + phone.chunks,
                    "fail_fast_s": timings,
                    "final": final.decode(),
                    "idle": idle_close,
                }
        finally:
            release.set()


async def check() -> None:
    results = [await run(23, b"Home", False), await run(256, IPHONE, True)]
    for result in results:
        timings = ", ".join(
            f"{reason} {seconds:.1f}s"
            for reason, seconds in result["fail_fast_s"].items()
        )
        print(
            f"slate.onboarding.check: MTU {result['mtu']}: hello, scan of 5 with a 5 s "
            f"link timeout, link, {timings}, oversized USB and BLE lines, "
            f"captive portal kept setup open, joined {result['final']} online, "
            "bearer matches the verifier, "
            "refusals kept the token and backed off, "
            "a refused fresh token never showed online, "
            "revoked erased only the token, relinked, setup frame kept Wi-Fi, forget, "
            f"enterprise join, {'idle close at 5 min, ' if result['idle'] else ''}"
            f"erase; {result['chunks']} notification chunks, "
            "no secret on serial"
        )


async def check_legacy_erase(image: Path) -> None:
    dump_tool = (
        core_folder()
        / "packages/framework-espidf/components/nvs_flash"
        / "nvs_partition_tool/nvs_tool.py"
    )
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        fixture, partition = folder / "legacy.csv", folder / "nvs.bin"
        fixture.write_text(
            "key,type,encoding,value\n"
            "nvs.net80211,namespace,,\nap.passwd,data,string,12345678\n"
            "untouched,namespace,,\nsentinel,data,u8,42\n"
        )
        subprocess.run(
            [
                sys.executable,
                "-m",
                "esp_idf_nvs_partition_gen",
                "generate",
                str(fixture),
                str(partition),
                "0x5000",
            ],
            check=True,
        )
        with image.open("r+b") as flash:
            flash.seek(0x9000)
            flash.write(partition.read_bytes())

        async with breadboard(provision_cloud=False) as bench:
            bench.link.send(b"!erase\n")
            await bench.link.wait_for("slate.setup: erased", 10)
            await bench.link.wait_for("rst:0xc (SW_CPU_RESET)", 30)

        with image.open("rb") as flash:
            flash.seek(0x9000)
            partition.write_bytes(flash.read(0x5000))
        entries = json.loads(
            subprocess.check_output(
                [
                    sys.executable,
                    str(dump_tool),
                    str(partition),
                    "-d",
                    "minimal",
                    "-f",
                    "json",
                ]
            )
        )
        assert not any(e["namespace"] == "nvs.net80211" for e in entries)
        assert any(e["namespace"] == "untouched" and e["data"] == 42 for e in entries)
        print(
            "slate.onboarding.check: legacy AP password erased, unrelated NVS preserved"
        )


def main() -> None:
    image = build_image()
    asyncio.run(check_legacy_erase(image))
    asyncio.run(check())


if __name__ == "__main__":
    main()
