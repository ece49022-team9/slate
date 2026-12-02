import base64
import io
import logging
import zlib
from dataclasses import dataclass

import numpy as np
from PIL import Image, ImageOps, UnidentifiedImageError

from slate.screen.cards import (
    BITMAP_CHUNK,
    IMAGE_BYTES,
    IMAGE_FPS,
    IMAGE_FRAMES,
    IMAGE_H,
    IMAGE_PIXELS,
    IMAGE_SCALE,
    IMAGE_W,
)
from slate.screen.draw import hex565

logger = logging.getLogger("slate.screen.bitmaps")
PHOTO_BUDGET = 24 * 1024
PHOTO_COLORS = (256, 128, 64, 32, 16)
ART_SIDE = 64
ART_COLORS = 16
CLEAR_CHARS = ". "
DECODE_PIXELS = 40_000_000


class BitmapError(ValueError):
    pass


@dataclass
class Bitmap:
    w: int
    h: int
    frames: int
    fps: int
    scale: int
    colors: int
    clear: int | None
    blob: bytes

    @property
    def crc(self) -> int:
        return zlib.crc32(self.blob) & 0xFFFFFFFF

    def meta(self, bitmap_id: str) -> dict:
        meta = {
            "id": bitmap_id,
            "w": self.w,
            "h": self.h,
            "frames": self.frames,
            "fps": self.fps,
            "scale": self.scale,
            "colors": self.colors,
            "bytes": len(self.blob),
            "crc": self.crc,
        }
        if self.clear is not None:
            meta["clear"] = self.clear
        return meta

    def chunks(self, bitmap_id: str, turn_id: str) -> list[dict]:
        parts = [
            self.blob[start : start + BITMAP_CHUNK]
            for start in range(0, len(self.blob), BITMAP_CHUNK)
        ]
        return [
            {
                "type": "bitmap",
                "turn_id": turn_id,
                "id": bitmap_id,
                "index": index,
                "count": len(parts),
                "data": base64.b64encode(part).decode("ascii"),
            }
            for index, part in enumerate(parts)
        ]


def pack(palette: list[int], frames: np.ndarray) -> bytes:
    head = np.asarray(palette, "<u2").tobytes()
    return zlib.compress(head + frames.astype(np.uint8).tobytes(), 9)


def unpack(meta: dict, blob: bytes) -> tuple[list[int], np.ndarray]:
    colors, frames = meta["colors"], meta.get("frames", 1)
    expected = colors * 2 + frames * meta["w"] * meta["h"]
    raw = zlib.decompressobj().decompress(blob, expected + 1)
    if len(raw) != expected:
        raise BitmapError("the bitmap does not inflate to its size")
    palette = [int(v) for v in np.frombuffer(raw[: colors * 2], "<u2")]
    indices = np.frombuffer(raw[colors * 2 :], np.uint8).reshape(
        frames, meta["h"], meta["w"]
    )
    if int(indices.max(initial=0)) >= colors:
        raise BitmapError("the bitmap uses a color it does not list")
    return palette, indices


def build(
    palette: list[int],
    frames: np.ndarray,
    fps: int,
    scale: int,
    clear: int | None,
) -> Bitmap:
    count, h, w = frames.shape
    if not 1 <= w <= IMAGE_W or not 1 <= h <= IMAGE_H:
        raise BitmapError(
            f"a {w}x{h} picture does not fit the {IMAGE_W}x{IMAGE_H} card"
        )
    if not 1 <= count <= IMAGE_FRAMES or w * h * count > IMAGE_PIXELS:
        raise BitmapError("the picture has too many frames for its size")
    if not 1 <= len(palette) <= 256:
        raise BitmapError("a picture needs 1 to 256 colors")
    scale = max(1, min(scale, IMAGE_SCALE, IMAGE_W // w, IMAGE_H // h))
    blob = pack(palette, frames)
    if len(blob) > IMAGE_BYTES:
        raise BitmapError(
            f"the picture compresses to {len(blob)} bytes, over the {IMAGE_BYTES} limit"
        )
    return Bitmap(
        w, h, count, max(1, min(fps, IMAGE_FPS)), scale, len(palette), clear, blob
    )


def pixel_art(frames: list[list[str]], palette: dict[str, str], fps: int = 4) -> Bitmap:
    if not frames or len(frames) > IMAGE_FRAMES:
        raise BitmapError(f"pixel art needs 1 to {IMAGE_FRAMES} frames")
    h = len(frames[0])
    w = max((len(row) for row in frames[0]), default=0)
    if not 1 <= w <= ART_SIDE or not 1 <= h <= ART_SIDE:
        raise BitmapError(f"pixel art is at most {ART_SIDE}x{ART_SIDE} pixels")
    keys = [key for key in palette if key not in CLEAR_CHARS]
    if any(len(key) != 1 for key in palette):
        raise BitmapError("palette keys are single characters")
    if len(keys) > ART_COLORS:
        raise BitmapError(f"pixel art has at most {ART_COLORS} colors")
    colors = []
    for key in keys:
        try:
            colors.append(hex565(palette[key]))
        except (ValueError, IndexError) as error:
            raise BitmapError(f"{palette[key]!r} is not a #RRGGBB color") from error
    clear = len(colors)
    lookup = {key: i for i, key in enumerate(keys)}
    grid = np.full((len(frames), h, w), clear, np.uint8)
    for f, rows in enumerate(frames):
        if len(rows) != h:
            raise BitmapError("every frame needs the same number of rows")
        for y, row in enumerate(rows):
            if len(row) > w:
                raise BitmapError("every row needs the same width")
            for x, ch in enumerate(row):
                if ch in CLEAR_CHARS:
                    continue
                if ch not in lookup:
                    raise BitmapError(f"{ch!r} is not in the palette")
                grid[f, y, x] = lookup[ch]
    used_clear = bool((grid == clear).any())
    palette565 = colors + ([0] if used_clear else [])
    return build(palette565, grid, fps, IMAGE_SCALE, clear if used_clear else None)


def open_picture(data: bytes) -> Image.Image:
    Image.MAX_IMAGE_PIXELS = DECODE_PIXELS
    try:
        image = Image.open(io.BytesIO(data))
        image.draft("RGB", (IMAGE_W * 2, IMAGE_H * 2))
        image = ImageOps.exif_transpose(image)
        image.load()
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as error:
        raise BitmapError("that file is not a picture Slate can read") from error
    if image.mode in ("RGBA", "LA", "P"):
        image = image.convert("RGBA")
        backdrop = Image.new("RGBA", image.size, (18, 22, 29, 255))
        image = Image.alpha_composite(backdrop, image)
    return image.convert("RGB")


def photo(
    data: bytes, w: int = IMAGE_W, h: int = IMAGE_H, fit: str = "cover"
) -> Bitmap:
    image = open_picture(data)
    if fit == "cover":
        image = ImageOps.fit(image, (w, h), Image.Resampling.LANCZOS)
    else:
        image = ImageOps.contain(image, (w, h), Image.Resampling.LANCZOS)
    for colors in PHOTO_COLORS:
        quantized = image.quantize(
            colors=colors,
            method=Image.Quantize.MEDIANCUT,
            dither=Image.Dither.FLOYDSTEINBERG,
        )
        raw = quantized.getpalette() or []
        rgb = np.asarray(raw[: 3 * 256], np.int64).reshape(-1, 3)
        indices = np.asarray(quantized, np.uint8)
        count = int(indices.max()) + 1
        palette = [
            int(((r >> 3) << 11) | ((g >> 2) << 5) | (b >> 3))
            for r, g, b in rgb[:count]
        ]
        size = len(pack(palette, indices[None, :, :]))
        if size <= PHOTO_BUDGET or colors == PHOTO_COLORS[-1]:
            return build(palette, indices[None, :, :], 1, 1, None)
        logger.info(
            "slate.screen.bitmaps: %d colors made %d bytes, trying fewer", colors, size
        )
    raise BitmapError("the picture does not compress small enough")
