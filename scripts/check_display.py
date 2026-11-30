import asyncio
import struct
import zlib

from hypothesis import given, settings
from hypothesis import strategies as st
from slate.board import ROOT
from slate.breadboard import Breadboard, Frame, breadboard, build_image

COLORS = [0xFFFF, 0x07E0, 0, 0x001F, 0xFFE0, 0xF81F]
LABELS = [set(), {0x07E0}, {0xFFFF}, {0x5D1F}, {0xFFE0}, {0xF81F}]
CENTER = 63 * 128 + 63
BAND = 18


def band(frame: Frame, line: int) -> set[int]:
    top = (1, 10)[line]
    return {pixel for pixel in frame.pixels[top * 128 : (top + 8) * 128] if pixel}


def check_orb(frame: Frame, state: int) -> None:
    colors = frame.pixels
    assert band(frame, 0) == {0xF800}, "slate.display: offline line must show in red"
    assert band(frame, 1) == LABELS[state], (
        f"slate.display: state {state} label colors {band(frame, 1)}"
    )
    below = colors[BAND * 128 :]
    if state == 2:
        assert not any(below), "slate.display: mute must blank everything but the band"
        return
    assert colors[CENTER] == COLORS[state], "slate.display: orb center has wrong color"
    assert all(color & ~COLORS[state] == 0 for color in below)
    assert 2000 < sum(color != 0 for color in below) < 7000
    for y in range(BAND, 128 - BAND):
        row = colors[y * 128 : (y + 1) * 128]
        assert row == row[::-1], "slate.display: orb must be horizontally centered"
        assert row == colors[(127 - y) * 128 : (128 - y) * 128]
        assert row[0] == row[-1] == 0, "slate.display: glow must fit within the panel"


async def show(bench: Breadboard, state: int) -> Frame:
    bench.link.type(str(state))
    if bench.link.state() != state:
        await bench.link.wait_for(f"slate.state: {state}")
    await bench.sleep(0.15)
    return bench.oled.frames[-1]


def save_png(frame: Frame) -> None:
    rows = bytearray()
    for y in range(128):
        rows.append(0)
        for color in frame.pixels[y * 128 : (y + 1) * 128]:
            r, g, b = color >> 11, (color >> 5) & 63, color & 31
            rows.extend(((r << 3) | (r >> 2), (g << 2) | (g >> 4), (b << 3) | (b >> 2)))

    def chunk(kind, value):
        crc = struct.pack(">I", zlib.crc32(kind + value))
        return struct.pack(">I", len(value)) + kind + value + crc

    image = b"\x89PNG\r\n\x1a\n"
    image += chunk(b"IHDR", struct.pack(">IIBBBBB", 128, 128, 8, 2, 0, 0, 0))
    image += chunk(b"IDAT", zlib.compress(rows))
    image += chunk(b"IEND", b"")
    path = ROOT / ".local/display-listen.png"
    path.write_bytes(image)
    print(f"slate.display: captured {path}")


def main() -> None:
    build_image()
    with asyncio.Runner() as runner:
        context = breadboard(connect_cloud=False)
        bench = runner.run(context.__aenter__())
        try:
            for state in range(6):
                check_orb(runner.run(show(bench, state)), state)

            first = runner.run(show(bench, 1))
            start = bench.oled.count
            runner.run(bench.sleep(4))
            frames = list(bench.oled.frames)[-(bench.oled.count - start) :]
            lit = [
                sum(1 for pixel in frame.pixels[BAND * 128 :] if pixel)
                for frame in frames
            ]
            assert max(lit) > 1.3 * min(lit), "slate.display: orb is not breathing"
            for before, after in zip(frames, frames[1:], strict=False):
                step = max(
                    abs(((a >> 5) & 63) - ((b >> 5) & 63))
                    for a, b in zip(before.pixels, after.pixels, strict=True)
                )
                assert step <= 10, f"slate.display: orb jumped {step} green levels"
            save_png(first)

            @settings(max_examples=15, deadline=None, print_blob=True)
            @given(states=st.lists(st.integers(0, 5), min_size=1, max_size=5))
            def check(states):
                for state in states:
                    frame = runner.run(show(bench, state))
                check_orb(frame, states[-1])

            check()
            print(
                "slate.display: flashed image in QEMU draws all six states with their "
                "labels and the offline line, blanks the orb on mute, breathes "
                "smoothly, and follows 15 generated state sequences"
            )
        finally:
            runner.run(context.__aexit__(None, None, None))


if __name__ == "__main__":
    main()
