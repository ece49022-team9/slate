import argparse
import asyncio
import getpass
from pathlib import Path

from bleak import BleakClient, BleakScanner
from bleak.backends.device import BLEDevice
from bleak.backends.scanner import AdvertisementData
from slate.setup_protocol import ReplyStream
from slate.voice.device import cloud, socket_url
from slate.wifi import BLE_LINE_MAX, ca_commands, wifi_command

SERVICE = "5a7e0001-6a1b-4c3e-9f5d-8b2c1e0d4a10"
COMMAND = "5a7e0002-6a1b-4c3e-9f5d-8b2c1e0d4a10"
STATUS = "5a7e0003-6a1b-4c3e-9f5d-8b2c1e0d4a10"
SETUP_SECONDS = 90
WRITE_BYTES = 180


def in_setup(device: BLEDevice, advertisement: AdvertisementData) -> bool:
    name = advertisement.local_name or device.name or ""
    return name.startswith("Slate-") or SERVICE in advertisement.service_uuids


async def status(statuses: asyncio.Queue[str], *expected: str) -> str:
    async with asyncio.timeout(SETUP_SECONDS):
        while True:
            line = await statuses.get()
            print(f"slate.pair: {line}")
            if line.startswith("error"):
                raise RuntimeError(f"slate.pair: Slate reported {line}")
            if line.startswith(expected):
                return line


async def set_up(wifi: str, ca: list[str], scan_seconds: float) -> None:
    url, token = cloud()
    cloud_line = f"cloud {socket_url(url)} {token}"
    for line in (*ca, wifi, cloud_line):
        if len(line.encode()) > BLE_LINE_MAX:
            raise ValueError(
                f"slate.pair: a setup line is over {BLE_LINE_MAX} bytes for Bluetooth; "
                "use make provision over USB"
            )
    device = await BleakScanner.find_device_by_filter(in_setup, timeout=scan_seconds)
    if device is None:
        raise RuntimeError(
            "slate.pair: no Slate in setup mode nearby; send !setup over serial or "
            "erase its saved cloud settings"
        )
    statuses: asyncio.Queue[str] = asyncio.Queue()
    stream = ReplyStream()

    def notified(_, data: bytearray) -> None:
        for entry in stream.feed(bytes(data)):
            statuses.put_nowait(entry)

    async with BleakClient(device) as client:

        async def send(line: str) -> None:
            data = line.encode() + b"\n"
            for offset in range(0, len(data), WRITE_BYTES):
                await client.write_gatt_char(
                    COMMAND, data[offset : offset + WRITE_BYTES], response=True
                )

        print(
            f"slate.pair: connected to {device.name}; when macOS asks, enter the "
            "code shown on Slate's screen"
        )
        await client.start_notify(STATUS, notified)
        for line in ca:
            await send(line)
            await status(statuses, "ca ")
        for line in (wifi, cloud_line):
            await send(line)
        await status(statuses, "done")
    print(f"slate.pair: {device.name} saved Wi-Fi and the cloud address for {url}")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--ssid", required=True)
    parser.add_argument("--password", default="")
    parser.add_argument("--identity")
    parser.add_argument("--anonymous-identity")
    parser.add_argument("--ca-cert", type=Path)
    parser.add_argument("--server-domain")
    parser.add_argument("--scan-seconds", type=float, default=15)
    args = parser.parse_args()
    if args.server_domain and not args.ca_cert:
        parser.error("--server-domain needs --ca-cert")
    if args.ca_cert and not args.identity:
        parser.error("--ca-cert needs --identity")
    if args.identity and not args.password:
        args.password = getpass.getpass(
            f"Password for {args.identity} on {args.ssid}: "
        )
    try:
        wifi = wifi_command(
            args.ssid,
            args.password,
            args.identity or None,
            args.anonymous_identity,
            args.server_domain,
        )
        ca = ca_commands(args.ca_cert.read_bytes()) if args.ca_cert else []
    except (OSError, ValueError) as error:
        parser.error(str(error))
    asyncio.run(set_up(wifi, ca, args.scan_seconds))


if __name__ == "__main__":
    main()
