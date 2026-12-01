import asyncio
import json

from check_cloud_link import line, receive
from slate.bluetooth import COMMAND, SERVICE, STATUS, AttError, PairingError
from slate.breadboard import breadboard, build_image
from slate.setup_protocol import LINE_MAX, ReplyStream
from websockets.asyncio.server import serve

TOKEN = "slate-ble-fixture"
BURSTS = 40
WRITE_CHUNK = 180
PACKED = WRITE_CHUNK // len("scan\n")
TERMINAL = (
    b"scan end ",
    b"error scan",
    b"error busy",
    b"networks end ",
    b"error length",
)


def fields(data: bytes) -> dict[int, bytes]:
    result = {}
    while data:
        size = data[0]
        if size == 0 or size >= len(data):
            raise ValueError("slate.ble.check: malformed advertising data")
        result[data[1]] = data[2 : size + 1]
        data = data[size + 1 :]
    return result


async def passkey(bench, after: int) -> int:
    async with bench.timeout(10):
        while True:
            for entry in bench.link.lines[after:]:
                if entry.startswith("slate.ble: passkey "):
                    return int(entry.rsplit(" ", 1)[1])
            await bench.sleep(0.01)


async def check() -> None:
    accepted = asyncio.get_running_loop().create_future()
    release = asyncio.Event()

    async def handler(socket):
        assert socket.request.headers["Authorization"] == f"Bearer {TOKEN}"
        if not accepted.done():
            accepted.set_result(socket)
        await release.wait()

    async with serve(handler, "127.0.0.1", 0, compression=None) as server:
        port = server.sockets[0].getsockname()[1]
        try:
            async with breadboard(provision_cloud=False) as bench:
                phone = bench.bluetooth
                await line(bench.link, "slate.ble: advertising")
                adv = fields(phone.advertising_data)
                scan = fields(phone.scan_response)
                assert adv[1][0] & 3 == 2
                name = adv[9].decode()
                assert name == f"Slate-{phone.address[1]:02X}{phone.address[0]:02X}"
                assert scan[7] == SERVICE.bytes[::-1]
                phone.connect()
                await line(bench.link, "slate.ble: connected")
                assert await phone.exchange_mtu() == 256
                handles = await phone.discover()
                assert COMMAND in handles and STATUS in handles
                try:
                    await phone.write(handles[COMMAND], b"net eth\n")
                except AttError as error:
                    assert error.code in (5, 15), error
                else:
                    raise ValueError("slate.ble.check: unpaired write was accepted")

                async def wrong_passkey(after: int) -> int:
                    return await passkey(bench, after) ^ 1

                seen = len(bench.link.lines)
                try:
                    await phone.pair(lambda: wrong_passkey(seen))
                except PairingError:
                    await line(bench.link, "slate.ble: pairing failed")
                else:
                    raise ValueError("slate.ble.check: wrong passkey was accepted")
                if phone.connected:
                    phone.disconnect()
                async with bench.timeout(10):
                    while not phone.advertising:
                        await bench.sleep(0.01)
                seen = len(bench.link.lines)
                phone.connect()
                await phone.pair(lambda: passkey(bench, seen))
                assert await phone.exchange_mtu() == 256
                await line(bench.link, "slate.ble: paired")
                assert await phone.read(handles[STATUS]) == b"ready"
                await phone.subscribe(handles[STATUS])
                statuses = []
                stream = ReplyStream()

                async def status_until(predicate):
                    async with bench.timeout(30):
                        while not predicate():
                            handle, value = await phone.notifications.get()
                            assert handle == handles[STATUS]
                            statuses.extend(
                                entry.encode() for entry in stream.feed(value)
                            )

                async def send(text: str) -> None:
                    data = text.encode() + b"\n"
                    for offset in range(0, len(data), WRITE_CHUNK):
                        await phone.write(
                            handles[COMMAND], data[offset : offset + WRITE_CHUNK]
                        )

                for burst in range(BURSTS):
                    start = len(statuses)
                    for text in ("scan", "hello", "x" * (LINE_MAX + 1), "networks"):
                        await send(text)
                    await status_until(
                        lambda start=start: b"networks end 0" in statuses[start:]
                    )
                    got = statuses[start:]
                    for reply in (b"scan end 5", b"error length", b"networks end 0"):
                        assert reply in got, (burst, reply, got)
                    assert any(value.startswith(b"hello ") for value in got), got
                start = len(statuses)
                await phone.write(handles[COMMAND], b"scan\n" * PACKED)
                await send("x" * (LINE_MAX + 1))
                await send("networks")
                expected = PACKED + 2

                def terminal() -> list[bytes]:
                    return [v for v in statuses[start:] if v.startswith(TERMINAL)]

                try:
                    await status_until(lambda: len(terminal()) >= expected)
                except TimeoutError:
                    raise AssertionError(
                        f"slate.ble.check: {expected - len(terminal())} of {expected} "
                        f"replies to a packed write never arrived: {terminal()}"
                    ) from None
                assert b"error length" in terminal(), terminal()
                busy = terminal().count(b"error busy")

                long_line = ("x" * (LINE_MAX + 1) + "\n").encode()
                tail = len(long_line) - (len(long_line) - 1) % WRITE_CHUNK - 1
                for offset in range(0, tail, WRITE_CHUNK):
                    await phone.write(
                        handles[COMMAND], long_line[offset : offset + WRITE_CHUNK]
                    )
                start = len(statuses)
                phone.stall()
                scans = 0
                while True:
                    seen = len(bench.link.lines)
                    bench.link.type("!scan\n")
                    scans += 1
                    try:
                        async with bench.timeout(0.5):
                            while not any(
                                entry == "slate.setup: scan end 5"
                                for entry in bench.link.lines[seen:]
                            ):
                                await bench.sleep(0.01)
                    except TimeoutError:
                        break
                    assert scans < 40, "slate.ble.check: the stalled radio never filled"
                bench.alarm(1.0, phone.resume)
                try:
                    await phone.write(handles[COMMAND], long_line[tail:])
                except TimeoutError:
                    raise AssertionError(
                        "slate.ble.check: a write sent while the radio was stalled "
                        "never got its response"
                    ) from None
                try:
                    await status_until(
                        lambda: (
                            statuses[start:].count(b"scan end 5") == scans
                            and b"error length" in statuses[start:]
                        )
                    )
                except TimeoutError:
                    raise AssertionError(
                        f"slate.ble.check: replies lost across a stalled radio: "
                        f"{statuses[start:].count(b'scan end 5')} of {scans} scans, "
                        f"error length {b'error length' in statuses[start:]}"
                    ) from None
                dropped = [
                    entry
                    for entry in bench.link.lines
                    if entry.startswith(
                        ("slate.ble: reply stream", "slate.ble: setup writes")
                    )
                ]
                assert not dropped, dropped
                await phone.write(handles[COMMAND], b"net eth\n")
                await status_until(
                    lambda: any(value.startswith(b"net up ") for value in statuses)
                )
                await phone.write(
                    handles[COMMAND], f"cloud ws://10.0.2.2:{port} {TOKEN}\n".encode()
                )
                await status_until(lambda: b"done" in statuses)
                assert b"saved net" in statuses, statuses
                assert b"saved cloud" in statuses, statuses
                assert any(value.startswith(b"net up ") for value in statuses), statuses
                await line(bench.link, "slate.ble: stopped")
                async with asyncio.timeout(30):
                    socket = await accepted
                    hello = await receive(socket, "hello")
                assert hello["mcu"] == "esp32-wroom-32", json.dumps(hello)
                commands = ",".join(
                    f"{opcode:04x}" for opcode in sorted(phone.commands)
                )
                print(
                    f"slate.ble.check: advertising, ATT security, wrong passkey, "
                    f"Secure Connections, {BURSTS} back-to-back reply bursts, "
                    f"{PACKED} commands in one write ({busy} busy), "
                    f"a stalled radio with {scans} queued scans, "
                    f"provisioning, notifications, cloud hello; "
                    f"HCI={commands}"
                )
        finally:
            release.set()


def main() -> None:
    build_image()
    asyncio.run(check())


if __name__ == "__main__":
    main()
