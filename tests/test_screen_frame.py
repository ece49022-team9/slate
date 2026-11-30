import struct
import tempfile
import unittest
import zlib
from pathlib import Path

import numpy as np
from hypothesis import assume, given, settings
from hypothesis import strategies as st
from slate import screen_frame
from slate.link import Link
from slate.screen_frame import HEADER, MAGIC, RAW, RUNS, decode_runs, encode, scan

sizes = st.tuples(st.integers(1, 24), st.integers(1, 24))
FEW_COLORS = st.integers(1, 6)


@st.composite
def images(draw, palette_size=FEW_COLORS):
    width, height = draw(sizes)
    palette = draw(
        st.lists(st.integers(0, 0xFFFF), min_size=1, max_size=draw(palette_size))
    )
    picks = draw(
        st.lists(
            st.integers(0, len(palette) - 1),
            min_size=width * height,
            max_size=width * height,
        )
    )
    return np.array([palette[i] for i in picks], np.uint16).reshape(height, width)


lines = st.text(st.characters(min_codepoint=32, max_codepoint=126), max_size=40).map(
    lambda text: ("line", text)
)
audio = st.lists(st.integers(-32768, 32767), min_size=1, max_size=64).map(
    lambda samples: ("audio", struct.pack(f"<{len(samples)}h", *samples))
)
screens = images().map(lambda pixels: ("screen", pixels))


def wire(item) -> bytes:
    kind, value = item
    if kind == "line":
        return value.encode() + b"\r\n"
    if kind == "audio":
        return bytes([0, len(value) & 0xFF, len(value) >> 8]) + value
    return encode(value, frame=7)


def feed(stream: bytes, cuts: list[int]) -> tuple[Link, list[np.ndarray]]:
    bounds = sorted({0, len(stream), *(cut % (len(stream) + 1) for cut in cuts)})
    seen: list[np.ndarray] = []
    with tempfile.TemporaryDirectory() as directory:
        link = Link(bytearray().extend, Path(directory) / "serial.log")
        original = link.screen_frame

        def keep(frame) -> None:
            seen.append(frame.pixels)
            original(frame)

        link.screen_frame = keep
        try:
            for start, end in zip(bounds, bounds[1:], strict=False):
                link.feed(stream[start:end])
        finally:
            link.close()
    return link, seen


class ScreenFrameTests(unittest.TestCase):
    @settings(max_examples=300)
    @given(images(), st.sampled_from([None, RAW, RUNS]))
    def test_round_trips_every_image_in_every_format(self, pixels, form):
        if form == RUNS:
            assume(len(screen_frame.encode_runs(pixels)) <= 2 * pixels.size)
        result = scan(encode(pixels, frame=42, flags=1, copy_us=99, form=form))
        self.assertEqual(result.kind, "frame")
        frame = result.frame
        np.testing.assert_array_equal(frame.pixels, pixels)
        self.assertEqual(
            (frame.frame, frame.flags, frame.copy_us, frame.pattern), (42, 1, 99, True)
        )

    @settings(max_examples=300)
    @given(images(st.integers(1, 64)))
    def test_runs_never_exceed_raw_plus_one_token_per_literal_block(self, pixels):
        runs = screen_frame.encode_runs(pixels)
        self.assertLessEqual(len(runs), 2 * pixels.size + 2 * (pixels.size // 3 + 1))
        np.testing.assert_array_equal(decode_runs(runs, pixels.size), pixels.ravel())
        automatic = scan(encode(pixels)).frame
        self.assertLessEqual(automatic.wire_bytes, 2 * pixels.size + HEADER.size + 4)

    def test_a_dark_screen_with_an_orb_compresses_well(self):
        y, x = np.mgrid[0:240, 0:320]
        pixels = np.where((x - 159) ** 2 + (y - 119) ** 2 < 40**2, 0x07E0, 0)
        frame = scan(encode(pixels.astype(np.uint16))).frame
        self.assertEqual(frame.format, RUNS)
        self.assertLess(frame.wire_bytes, 2000)

    def test_crc_matches_zlib_over_everything_after_the_magic(self):
        message = encode(np.full((2, 3), 0x1234, np.uint16))
        (crc,) = struct.unpack("<I", message[-4:])
        self.assertEqual(crc, zlib.crc32(message[len(MAGIC) : -4]))

    @settings(max_examples=200)
    @given(images(), st.data())
    def test_any_flipped_bit_is_rejected_or_skipped_never_accepted(self, pixels, data):
        message = bytearray(encode(pixels))
        bit = data.draw(st.integers(0, 8 * len(message) - 1))
        message[bit // 8] ^= 1 << (bit % 8)
        result = scan(message)
        if result.kind == "frame":
            np.testing.assert_array_equal(result.frame.pixels, pixels)
            self.fail("a damaged frame was accepted")
        self.assertIn(result.kind, ("bad", "skip", "more"))

    def test_long_runs_and_literals_split_at_the_token_cap(self):
        flat = np.zeros((1, 70_000), np.uint16)
        runs = screen_frame.encode_runs(flat)
        self.assertEqual(len(runs), 4 * 3)
        np.testing.assert_array_equal(decode_runs(runs, flat.size), flat.ravel())
        noise = np.arange(70_000, dtype=np.uint32).astype(np.uint16).reshape(1, -1)
        runs = screen_frame.encode_runs(noise)
        self.assertEqual(len(runs), 2 * noise.size + 2 * 3)
        np.testing.assert_array_equal(decode_runs(runs, noise.size), noise.ravel())
        frame = scan(encode(noise.reshape(250, 280))).frame
        self.assertEqual(frame.format, RAW)
        np.testing.assert_array_equal(frame.pixels, noise.reshape(250, 280))

    def test_decoder_rejects_payloads_with_the_wrong_pixel_count(self):
        with self.assertRaises(ValueError):
            decode_runs(struct.pack("<HH", 0x8000 | 5, 1), 4)
        with self.assertRaises(ValueError):
            decode_runs(struct.pack("<HH", 0x8000 | 3, 1), 4)
        with self.assertRaises(ValueError):
            decode_runs(struct.pack("<H", 0), 0)

    def test_a_header_that_is_not_a_frame_is_skipped_one_byte_at_a_time(self):
        self.assertEqual(scan(b"\x01hello").kind, "skip")
        self.assertEqual(scan(MAGIC[:3]).kind, "more")
        bogus = HEADER.pack(MAGIC, 9, RUNS, 0, 320, 240, 0, 0, 10)
        self.assertEqual(scan(bogus).kind, "skip")
        oversized = HEADER.pack(MAGIC, 1, RUNS, 0, 2, 2, 0, 0, 9)
        self.assertEqual(scan(oversized).kind, "skip")


class LinkScreenTests(unittest.TestCase):
    @settings(max_examples=200)
    @given(
        st.lists(st.one_of(lines, audio, screens), max_size=10),
        st.lists(st.integers(0)),
    )
    def test_lines_audio_and_screens_survive_any_chunking(self, items, cuts):
        link, seen = feed(b"".join(map(wire, items)), cuts)
        heard = []
        while not link.audio.empty():
            heard.append(link.audio.get_nowait())
        self.assertEqual(link.lines, [value for kind, value in items if kind == "line"])
        self.assertEqual(heard, [value for kind, value in items if kind == "audio"])
        expected = [value for kind, value in items if kind == "screen"]
        self.assertEqual(len(seen), len(expected))
        for got, want in zip(seen, expected, strict=True):
            np.testing.assert_array_equal(got, want)
        self.assertEqual(link.screen_errors, [])

    @settings(max_examples=100)
    @given(lines, images(), lines, st.lists(st.integers(0)))
    def test_a_damaged_frame_is_dropped_whole_and_the_next_line_survives(
        self, before, pixels, after, cuts
    ):
        message = bytearray(encode(pixels))
        message[HEADER.size] ^= 0xFF
        stream = wire(before) + bytes(message) + wire(after)
        link, seen = feed(stream, cuts)
        self.assertEqual(seen, [])
        self.assertEqual(link.lines, [before[1], after[1]])
        self.assertEqual(len(link.screen_errors), 1)

    @settings(max_examples=100)
    @given(images(), st.integers(1, 10_000), lines, images(), st.lists(st.integers(0)))
    def test_a_truncated_frame_never_hides_the_next_frame(
        self, first, cut, middle, second, cuts
    ):
        message = encode(first)
        truncated = message[: max(HEADER.size, len(message) - cut)]
        stream = truncated + wire(middle) + encode(second)
        link, seen = feed(stream, cuts)
        self.assertTrue(seen)
        np.testing.assert_array_equal(seen[-1], second)

    def test_a_stray_0x01_inside_text_is_dropped_and_the_line_survives(self):
        link, seen = feed(b"slate.x: a\x01b\r\nslate.y: c\r\n", [3, 9])
        self.assertEqual(link.lines, ["slate.x: ab", "slate.y: c"])
        self.assertEqual(seen, [])

    def test_a_run_of_zero_bytes_makes_no_audio(self):
        link, seen = feed(b"slate.z: ok\r\n" + bytes(500), [])
        self.assertTrue(link.audio.empty())
        self.assertEqual(link.lines, ["slate.z: ok"])


if __name__ == "__main__":
    unittest.main()
