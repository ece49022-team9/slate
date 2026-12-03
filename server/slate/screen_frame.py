import struct
import zlib
from dataclasses import dataclass

import numpy as np

from slate.st7789 import png, rgb888

MAGIC = b"\x01SCRN"
HEADER = struct.Struct("<5sBBBHHIII")
CRC = struct.Struct("<I")
VERSION = 1
RAW = 1
RUNS = 2
PATTERN = 1
MAX_SIDE = 1024
MAX_RUN = 0x7FFF
REQUEST = b"v"


@dataclass(frozen=True)
class ScreenFrame:
    width: int
    height: int
    frame: int
    flags: int
    format: int
    copy_us: int
    wire_bytes: int
    pixels: np.ndarray

    @property
    def pattern(self) -> bool:
        return bool(self.flags & PATTERN)

    @property
    def format_name(self) -> str:
        return "runs" if self.format == RUNS else "raw"

    def png(self) -> bytes:
        return png(rgb888(self.pixels))


@dataclass(frozen=True)
class Scan:
    kind: str
    size: int
    frame: ScreenFrame | None = None
    error: str | None = None


def encode_runs(pixels: np.ndarray) -> bytes:
    flat = [int(value) for value in np.asarray(pixels, np.uint16).ravel()]
    out = bytearray()
    count = len(flat)
    i = 0
    while i < count:
        run = 1
        while i + run < count and run < MAX_RUN and flat[i + run] == flat[i]:
            run += 1
        if run >= 3:
            out += struct.pack("<HH", 0x8000 | run, flat[i])
            i += run
            continue
        start = i
        literal = 0
        while i < count and literal < MAX_RUN:
            if (
                literal
                and i + 2 < count
                and flat[i] == flat[i + 1]
                and flat[i] == flat[i + 2]
            ):
                break
            i += 1
            literal += 1
        out += struct.pack(f"<H{literal}H", literal, *flat[start : start + literal])
    return bytes(out)


def decode_runs(payload: bytes, count: int) -> np.ndarray:
    words = np.frombuffer(payload, "<u2") if len(payload) % 2 == 0 else None
    if words is None:
        raise ValueError(f"run-length payload has an odd length {len(payload)}")
    parts: list[np.ndarray] = []
    total = 0
    at = 0
    while at < len(words):
        token = int(words[at])
        at += 1
        length = token & MAX_RUN
        if not length:
            raise ValueError(f"zero-length token at word {at - 1}")
        if token & 0x8000:
            if at >= len(words):
                raise ValueError("run token without a pixel")
            parts.append(np.full(length, words[at], np.uint16))
            at += 1
        else:
            if at + length > len(words):
                raise ValueError("literal runs past the payload")
            parts.append(words[at : at + length].astype(np.uint16))
            at += length
        total += length
        if total > count:
            raise ValueError(f"payload decodes to more than {count} pixels")
    if total != count:
        raise ValueError(f"payload decodes to {total} pixels, expected {count}")
    return np.concatenate(parts) if parts else np.zeros(0, np.uint16)


def encode(
    pixels: np.ndarray,
    frame: int = 0,
    flags: int = 0,
    copy_us: int = 0,
    form: int | None = None,
) -> bytes:
    pixels = np.asarray(pixels, np.uint16)
    height, width = pixels.shape
    raw = pixels.astype("<u2").tobytes()
    runs = encode_runs(pixels) if form in (None, RUNS) else b""
    if form == RUNS or (form is None and len(runs) <= len(raw)):
        chosen, payload = RUNS, runs
    else:
        chosen, payload = RAW, raw
    header = HEADER.pack(
        MAGIC, VERSION, chosen, flags, width, height, frame, copy_us, len(payload)
    )
    return (
        header
        + payload
        + CRC.pack(zlib.crc32(header[len(MAGIC) :] + payload) & 0xFFFFFFFF)
    )


def partial_magic(buffer: bytes | bytearray, end: int) -> bool:
    start = max(1, end - len(MAGIC) + 1)
    return any(
        MAGIC.startswith(bytes(buffer[at:]))
        for at in range(start, min(end, len(buffer)))
        if len(buffer) - at < len(MAGIC)
    )


def resume(buffer: bytes | bytearray, end: int) -> int:
    later = bytes(buffer[1 : end + len(MAGIC) - 1]).find(MAGIC)
    return end if later < 0 else later + 1


def cut_short(buffer: bytes | bytearray) -> int | None:
    data = bytes(buffer)
    at = 1
    while (at := data.find(MAGIC, at)) > 0:
        if scan(data[at:], nested=True).kind == "frame":
            return at
        at += 1
    return None


def scan(buffer: bytes | bytearray, nested: bool = False) -> Scan:
    head = bytes(buffer[: len(MAGIC)])
    if not MAGIC.startswith(head):
        return Scan("skip", 1)
    if len(buffer) < HEADER.size:
        return Scan("more", 0)
    _, version, form, flags, width, height, frame, copy_us, size = HEADER.unpack_from(
        buffer
    )
    if (
        version != VERSION
        or form not in (RAW, RUNS)
        or not 0 < width <= MAX_SIDE
        or not 0 < height <= MAX_SIDE
        or size > 2 * width * height
        or (form == RAW and size != 2 * width * height)
    ):
        return Scan("skip", 1)
    end = HEADER.size + size + CRC.size
    if len(buffer) < end:
        later = None if nested else cut_short(buffer)
        if later is None:
            return Scan("more", 0)
        return Scan("bad", later, error=f"frame {frame} was cut short")
    body = bytes(buffer[len(MAGIC) : HEADER.size + size])
    (crc,) = CRC.unpack_from(buffer, HEADER.size + size)
    if zlib.crc32(body) & 0xFFFFFFFF != crc:
        next_at = resume(buffer, end)
        if next_at == end and partial_magic(buffer, end):
            return Scan("more", 0)
        return Scan("bad", next_at, error=f"CRC mismatch on frame {frame}")
    payload = body[HEADER.size - len(MAGIC) :]
    try:
        flat = (
            np.frombuffer(payload, "<u2").astype(np.uint16)
            if form == RAW
            else decode_runs(payload, width * height)
        )
    except ValueError as error:
        return Scan("bad", resume(buffer, end), error=f"frame {frame}: {error}")
    return Scan(
        "frame",
        end,
        ScreenFrame(
            width,
            height,
            frame,
            flags,
            form,
            copy_us,
            end,
            flat.reshape(height, width),
        ),
    )
