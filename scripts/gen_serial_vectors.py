import json
import struct
import tempfile
import zlib
from pathlib import Path

import numpy as np
from slate import screen_frame
from slate.link import Link
from slate.screen_frame import HEADER, MAGIC, RAW, RUNS, encode, scan
from slate.st7789 import rgb888

OUT = Path(__file__).resolve().parents[1] / "tests/vectors/serial_frames.json"


def hex_bytes(data: bytes) -> str:
    return data.hex()


def make_orb_small() -> np.ndarray:
    y, x = np.mgrid[0:16, 0:12]
    return np.where((x - 6) ** 2 + (y - 8) ** 2 < 4**2, 0x07E0, 0x0000).astype(
        np.uint16
    )


def make_noise(height: int, width: int) -> np.ndarray:
    values = np.arange(height * width, dtype=np.uint32)
    mixed = ((values * 2654435761) ^ (values >> 3)) & 0xFFFF
    return mixed.astype(np.uint16).reshape(height, width)


def encode_vector(
    name: str,
    pixels: np.ndarray,
    frame: int = 0,
    flags: int = 0,
    copy_us: int = 0,
    form: int | None = None,
) -> dict:
    wire = encode(pixels, frame=frame, flags=flags, copy_us=copy_us, form=form)
    result = scan(wire)
    assert result.kind == "frame" and result.frame is not None
    return {
        "name": name,
        "width": int(pixels.shape[1]),
        "height": int(pixels.shape[0]),
        "pixels": [int(v) for v in pixels.ravel()],
        "frame": frame,
        "flags": flags,
        "copy_us": copy_us,
        "form": form,
        "expected_format": result.frame.format,
        "wire": hex_bytes(wire),
    }


def scan_vector(name: str, data: bytes) -> dict:
    result = scan(data)
    entry: dict = {
        "name": name,
        "data": hex_bytes(data),
        "kind": result.kind,
        "size": result.size,
        "has_error": result.error is not None,
    }
    if result.frame is not None:
        entry["frame"] = {
            "width": result.frame.width,
            "height": result.frame.height,
            "frame": result.frame.frame,
            "flags": result.frame.flags,
            "format": result.frame.format,
            "copy_us": result.frame.copy_us,
            "wire_bytes": result.frame.wire_bytes,
            "pixels": [int(v) for v in result.frame.pixels.ravel()],
        }
    return entry


def stream_vector(name: str, chunks: list[bytes]) -> dict:
    seen_frames: list[dict] = []
    with tempfile.TemporaryDirectory() as directory:
        link = Link(bytearray().extend, Path(directory) / "serial.log")
        original = link.screen_frame

        def capture(frame) -> None:
            seen_frames.append(
                {
                    "width": frame.width,
                    "height": frame.height,
                    "frame": frame.frame,
                    "flags": frame.flags,
                    "format": frame.format,
                    "copy_us": frame.copy_us,
                    "wire_bytes": frame.wire_bytes,
                    "pixels": [int(v) for v in frame.pixels.ravel()],
                }
            )
            original(frame)

        link.screen_frame = capture
        try:
            for chunk in chunks:
                link.feed(chunk)
        finally:
            link.close()
        audio: list[str] = []
        while not link.audio.empty():
            audio.append(hex_bytes(link.audio.get_nowait()))
        return {
            "name": name,
            "chunks": [hex_bytes(chunk) for chunk in chunks],
            "lines": list(link.lines),
            "audio": audio,
            "frames": seen_frames,
            "screen_error_count": len(link.screen_errors),
        }


def build() -> dict:
    solid = np.full((3, 4), 0x1234, np.uint16)
    orb = make_orb_small()
    noise = make_noise(4, 5)
    mixed_runs = np.array(
        [
            [
                0x0001,
                0x0002,
                0xFFFF,
                0xFFFF,
                0xFFFF,
                0xFFFF,
                0xFFFF,
                0x0003,
                0x0004,
                0x0004,
            ]
        ],
        np.uint16,
    )
    single = np.array([[0xF800]], np.uint16)

    encodes = [
        encode_vector("solid_auto", solid, frame=1, flags=0, copy_us=420),
        encode_vector("solid_raw", solid, frame=2, flags=1, copy_us=88, form=RAW),
        encode_vector("orb_auto", orb, frame=7, flags=0, copy_us=1250),
        encode_vector("noise_auto", noise, frame=9, flags=0, copy_us=310),
        encode_vector(
            "mixed_runs", mixed_runs, frame=12, flags=0, copy_us=55, form=RUNS
        ),
        encode_vector("single_pixel", single, frame=0, flags=1, copy_us=0),
    ]

    rgb_samples = [
        0x0000,
        0xFFFF,
        0xF800,
        0x07E0,
        0x001F,
        0x1234,
        0x8410,
        0xFFE0,
        0x07FF,
    ]
    rgb_arr = np.array([rgb_samples], np.uint16)
    rgb_out = rgb888(rgb_arr)[0].tolist()

    valid_wire = encode(solid, frame=5, flags=0, copy_us=100)
    flipped_payload = bytearray(valid_wire)
    flipped_payload[HEADER.size] ^= 0x5A
    flipped_crc = bytearray(valid_wire)
    flipped_crc[-1] ^= 0x01
    truncated = valid_wire[: HEADER.size + 2]
    second_wire = encode(single, frame=6, flags=0, copy_us=12)

    cut_one = encode(np.zeros((1, 1), np.uint16), frame=1)[:-1]
    ends_in_0x01 = encode(np.full((20, 14), 0xFFFD, np.uint16), frame=2)
    assert ends_in_0x01[-1] == 0x01
    tail_0x01 = encode(np.full((3, 4), 945, np.uint16), frame=3)
    assert tail_0x01[-1] == 0x01
    claims_more = encode(np.full((2, 7), 0x0841, np.uint16), frame=4, form=RAW)
    cut_header = claims_more[: len(claims_more) - len(tail_0x01)]
    assert len(cut_header) >= HEADER.size

    bad_runs_payload = struct.pack("<HH", 0x8000 | 99, 0x1234)
    bad_runs_header = HEADER.pack(MAGIC, 1, RUNS, 0, 2, 2, 13, 0, len(bad_runs_payload))
    bad_runs_wire = (
        bad_runs_header
        + bad_runs_payload
        + struct.pack(
            "<I",
            zlib.crc32(bad_runs_header[len(MAGIC) :] + bad_runs_payload) & 0xFFFFFFFF,
        )
    )

    zero_token_payload = struct.pack("<H", 0)
    zero_token_header = HEADER.pack(
        MAGIC, 1, RUNS, 0, 1, 1, 14, 0, len(zero_token_payload)
    )
    zero_token_wire = (
        zero_token_header
        + zero_token_payload
        + struct.pack(
            "<I",
            zlib.crc32(zero_token_header[len(MAGIC) :] + zero_token_payload)
            & 0xFFFFFFFF,
        )
    )

    odd_runs_payload = b"\x01\x00\x00"
    odd_runs_header = HEADER.pack(MAGIC, 1, RUNS, 0, 1, 1, 15, 0, len(odd_runs_payload))
    odd_runs_wire = (
        odd_runs_header
        + odd_runs_payload
        + struct.pack(
            "<I",
            zlib.crc32(odd_runs_header[len(MAGIC) :] + odd_runs_payload) & 0xFFFFFFFF,
        )
    )

    scans = [
        scan_vector("valid_solid", valid_wire),
        scan_vector("not_magic", b"\x01hello"),
        scan_vector("partial_magic", MAGIC[:3]),
        scan_vector("short_header", MAGIC + b"\x01\x02"),
        scan_vector("bad_version", HEADER.pack(MAGIC, 9, RUNS, 0, 4, 3, 0, 0, 4)),
        scan_vector("bad_format", HEADER.pack(MAGIC, 1, 3, 0, 4, 3, 0, 0, 4)),
        scan_vector("zero_width", HEADER.pack(MAGIC, 1, RUNS, 0, 0, 3, 0, 0, 4)),
        scan_vector("oversized_side", HEADER.pack(MAGIC, 1, RUNS, 0, 1025, 3, 0, 0, 4)),
        scan_vector("raw_wrong_size", HEADER.pack(MAGIC, 1, RAW, 0, 2, 2, 0, 0, 6)),
        scan_vector(
            "runs_oversized_payload", HEADER.pack(MAGIC, 1, RUNS, 0, 2, 2, 0, 0, 9)
        ),
        scan_vector("truncated_waiting", truncated),
        scan_vector(
            "truncated_then_valid", truncated + b"slate.x: ok\r\n" + second_wire
        ),
        scan_vector("crc_mismatch_payload", bytes(flipped_payload)),
        scan_vector("crc_mismatch_crc", bytes(flipped_crc)),
        scan_vector(
            "crc_mismatch_partial_tail_magic", bytes(flipped_crc)[:-1] + MAGIC[:2]
        ),
        scan_vector(
            "crc_mismatch_then_frame_ending_in_0x01",
            cut_one + b"\r\n" + ends_in_0x01,
        ),
        scan_vector(
            "cut_header_then_whole_frame_ending_in_0x01_at_its_claimed_end",
            cut_header + tail_0x01,
        ),
        scan_vector("bad_runs_count", bad_runs_wire),
        scan_vector("zero_run_token", zero_token_wire),
        scan_vector("odd_runs_payload", odd_runs_wire),
    ]

    audio_sample = struct.pack("<4h", 100, -200, 32767, -32768)
    audio_wire = (
        bytes([0, len(audio_sample) & 0xFF, len(audio_sample) >> 8]) + audio_sample
    )

    interleaved = (
        b"slate.state: 0\r\n"
        + valid_wire
        + audio_wire
        + b"slate.mic: 320 samples, rms=120, peak=400\r\n"
        + second_wire
        + b"slate.state: 1\n"
    )
    chunked_7 = [interleaved[i : i + 7] for i in range(0, len(interleaved), 7)]

    streams = [
        stream_vector("interleaved_7byte_chunks", chunked_7),
        stream_vector(
            "stray_0x01_in_text",
            [b"slate.x: a", b"\x01b\r\nslate.y: c\r\n"],
        ),
        stream_vector(
            "zero_byte_run_no_audio",
            [b"slate.z: ok\r\n", bytes(120), b"slate.z: done\r\n"],
        ),
        stream_vector(
            "damaged_frame_recovers_next_line",
            [b"before\r\n", bytes(flipped_payload), b"after\r\n"],
        ),
        stream_vector(
            "truncated_frame_resyncs_to_next_frame",
            [truncated, b"middle\r\n", second_wire, b"tail\r\n"],
        ),
        stream_vector(
            "cut_frame_then_frame_ending_in_0x01_in_one_chunk",
            [cut_one + b"\r\n" + ends_in_0x01],
        ),
        stream_vector(
            "cut_header_then_whole_frame_ending_at_its_claimed_end",
            [cut_header + tail_0x01],
        ),
        stream_vector(
            "partial_magic_split_across_chunks",
            [valid_wire[:2], valid_wire[2:10], valid_wire[10:]],
        ),
    ]

    return {
        "version": screen_frame.VERSION,
        "header_size": HEADER.size,
        "crc_size": screen_frame.CRC.size,
        "rgb565": [
            {"pixel": pixel, "rgb": rgb}
            for pixel, rgb in zip(rgb_samples, rgb_out, strict=True)
        ],
        "encodes": encodes,
        "scans": scans,
        "streams": streams,
    }


def main() -> None:
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(build(), indent=2) + "\n")
    print(f"wrote {OUT}")


if __name__ == "__main__":
    main()
