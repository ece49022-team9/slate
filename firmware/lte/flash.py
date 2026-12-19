import argparse
import hashlib
import os
import sys
import time
from pathlib import Path

import esptool
import serial
from serial.tools.list_ports import comports

ROOT = Path(__file__).resolve().parent
APP = 0x10000
SECTOR = 4096
BLANK = b"\xff" * (2 * SECTOR)
INITIAL = bytearray(BLANK)
INITIAL[:4] = (1).to_bytes(4, "little")
INITIAL[28:32] = bytes.fromhex("9a984347")
BOOTED = INITIAL.copy()
BOOTED[24:28] = (2).to_bytes(4, "little")
INITIAL[SECTOR : SECTOR + 4] = bytes(4)


def require(valid, message):
    if not valid:
        raise SystemExit(message)


def digest(data):
    return hashlib.sha256(data).digest()


def artifact(name):
    checks = {
        n: h
        for h, n in (s.split() for s in (ROOT / "SHA256SUMS").read_text().splitlines())
    }
    data = (ROOT / name).read_bytes()
    require(digest(data).hex() == checks[name], f"Checksum failed for {name}")
    return data


def validate_layout(table, ota):
    require(table == artifact("partitions.bin"), "Unexpected partition table")
    require(
        ota in (INITIAL, BOOTED),
        "Unconfirmed app0. Boot the original app once before installing. No write.",
    )


def original(data):
    return (
        data[:1] == b"\xe9"
        and data[12:14] == b"\x09\x00"
        and data[80:89] == b"firmware\x00"
    )


def prepare(action, backup, identity, current, scan):
    if action == "install":
        require(original(current), "Expected the Slate firmware in app0")
        with backup.open("xb") as file:
            file.write(digest(identity + current) + current)
            file.flush()
            os.fsync(file.fileno())
        require(
            backup.read_bytes() == digest(identity + current) + current, "Backup failed"
        )
        return scan
    saved = backup.read_bytes()
    data = saved[32:]
    require(
        len(data) == len(scan)
        and original(data)
        and saved[:32] == digest(identity + data),
        "Bad backup or wrong device",
    )
    require(
        action == "recover" or current == scan,
        "Expected scanner. Use recover only after an interrupted write.",
    )
    return data


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["install", "console", "restore", "recover"])
    parser.add_argument("--port")
    args = parser.parse_args()
    port = args.port
    if not port:
        ports = [p.device for p in comports() if (p.vid, p.pid) == (0x303A, 0x1001)]
        require(
            len(ports) == 1, "Specify --port for Slate's native USB Serial/JTAG port"
        )
        port = ports[0]
    if args.action == "console":
        os.execv(
            sys.executable,
            [
                sys.executable,
                "-m",
                "serial.tools.miniterm",
                port,
                "115200",
                "--rts",
                "0",
                "--dtr",
                "0",
            ],
        )
    data = artifact("cell_scan.bin")
    require(
        data[80:90] == b"cell_scan\x00" and len(data) < 0x600000, "Unexpected scanner"
    )
    scan = data.ljust((len(data) + SECTOR - 1) // SECTOR * SECTOR, b"\xff")
    backup = ROOT / "original.backup"
    os.umask(0o077)
    write = serial.Serial.write

    def paced(device, payload):
        for start in range(0, len(payload), 64):
            piece = payload[start : start + 64]
            require(write(device, piece) == len(piece), "Short USB write")
            time.sleep(len(piece) * 12 / device.baudrate)
        return len(payload)

    serial.Serial.write = paced
    with esptool.detect_chip(port) as rom:
        require(
            rom.CHIP_NAME == "ESP32-S3" and not rom.secure_download_mode,
            "Expected a Slate S3",
        )
        require(
            not rom.get_secure_boot_enabled()
            and not rom.get_flash_encryption_enabled(),
            "Protected board",
        )
        esp = esptool.run_stub(rom)
        esp.change_baud(460800)
        esptool.attach_flash(esp)
        require(esptool.detect_flash_size(esp) == "16MB", "Expected 16 MB flash")
        validate_layout(
            esptool.read_flash(esp, 0x8000, 3072), esptool.read_flash(esp, 0xE000, 8192)
        )
        current = esptool.read_flash(esp, APP, len(scan))
        tail = esptool.read_flash(esp, APP + len(scan), SECTOR)
        image = prepare(
            args.action, backup, bytes(esp.read_mac()) + tail, current, scan
        )
        esptool.write_flash(esp, [(APP, image)])
        require(
            esptool.read_flash(esp, APP, len(scan)) == image,
            "Readback mismatch. Keep the backup.",
        )
        print(
            "Verified scanner"
            if args.action == "install"
            else "Verified original application"
        )
        esptool.reset_chip(esp)


if __name__ == "__main__":
    main()
