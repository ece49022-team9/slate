import sys
import tempfile
from pathlib import Path

import flash


def refuse(*args):
    try:
        flash.prepare(*args)
    except (SystemExit, FileExistsError):
        return
    raise AssertionError("Accepted an invalid write")


def verify(kit, original, ota):
    flash.ROOT = kit
    table = flash.artifact("partitions.bin")
    flash.validate_layout(table, flash.BLANK)
    flash.validate_layout(table, ota)
    booted = bytearray(flash.BLANK)
    booted[:32] = ota[:32]
    booted[24:28] = bytes([2, 0, 0, 0])
    flash.validate_layout(table, booted)
    for t, o in ((table[:-1], ota), (table, b"\x02" + ota[1:])):
        try:
            flash.validate_layout(t, o)
        except SystemExit:
            continue
        raise AssertionError("Unexpected slot or partition table allowed")
    data = flash.artifact("cell_scan.bin")
    scan = data.ljust((len(data) + 4095) // 4096 * 4096, b"\xff")
    assert data[80:90] == b"cell_scan\0"
    with tempfile.TemporaryDirectory() as temp:
        saved = Path(temp) / "original.backup"
        prefix = original[: len(scan)]
        tail = original[len(scan) :]
        identity = tail[:4096]
        refuse("install", saved, identity, scan, scan)
        assert flash.prepare("install", saved, identity, prefix, scan) == scan
        refuse("install", saved, identity, prefix, scan)
        refuse("restore", saved, identity, prefix, scan)
        refuse("restore", saved, identity[::-1], scan, scan)
        restored = flash.prepare("restore", saved, identity, scan, scan)
        assert restored + tail == original
        assert (
            flash.prepare("recover", saved, identity, bytes(len(scan)), scan) == prefix
        )
        saved.write_bytes(saved.read_bytes()[:-1])
        refuse("restore", saved, identity, scan, scan)
        print(
            f"Verified install and restore for {len(scan)} bytes and all refusal cases"
        )


if __name__ == "__main__":
    factory = Path(sys.argv[2]).read_bytes()
    verify(Path(sys.argv[1]), factory[flash.APP :], factory[0xE000 : flash.APP])
