import math
from dataclasses import dataclass, replace

import numpy as np

CYCLE = 240
TWEEN = 8
EASE = [0, 10, 37, 77, 128, 179, 219, 246, 256]
BLINK_AT = 170
BLINK = [256, 150, 50, 24, 50, 150, 256]
SLEEP_AFTER = 900
CLOSED = 24
SAMPLES = 4
CLOSER = 8


@dataclass(frozen=True)
class Eye:
    x: int
    y: int
    half: int
    rad: int
    tilt: int


@dataclass(frozen=True)
class Face:
    left: Eye
    right: Eye
    open: int = 256


def eye(x: int, y: int, half: int, rad: int, tilt: int) -> Eye:
    return Eye(x, y, half * 5 // 4, rad * 5 // 4, tilt)


def face(*values: int) -> Face:
    return Face(eye(*values[:5]), eye(*values[5:10]))


EXPRESSIONS = {
    "neutral": face(41, -87, 31, 17, -25, 128, -109, 31, 17, -25),
    "attentive": face(-51, -38, 34, 17, 3, 102, -41, 34, 17, 3),
    "surprised": face(-68, 0, 0, 41, 0, 102, -7, 0, 41, 0),
    "excited": face(-51, 51, 17, 41, 8, 102, 41, 17, 41, 8),
    "happy": face(-51, -34, 17, 14, 80, 102, -51, 17, 14, 80),
    "laughing": face(-51, -82, 24, 14, 70, 102, -89, 24, 14, 110),
    "angry": face(-51, -48, 20, 14, 125, 98, -55, 20, 14, 55),
    "sad": face(-41, 68, 27, 17, -22, 92, 61, 27, 17, 22),
    "scared": face(-68, 61, 17, 44, 0, 85, 61, 17, 44, 0),
    "suspicious": face(-10, -34, 30, 17, -8, 130, -58, 0, 15, 0),
    "confused": face(-126, -41, 30, 17, -18, 17, -24, 14, 14, 62),
    "curious": face(7, 34, 34, 17, 20, 143, 0, 24, 17, 20),
    "proud": face(-48, -85, 17, 14, 78, 95, -92, 17, 14, 78),
    "shy": face(-130, 51, 17, 14, 10, -10, 34, 17, 14, 10),
    "unimpressed": face(-147, -24, 20, 11, 90, -10, -24, 20, 11, 90),
    "sleepy": face(-27, 24, 4, 17, 0, 102, 14, 4, 17, 0),
    "asleep": face(-41, 34, 24, 8, 90, 85, 34, 24, 8, 90),
}
STATE_EXPRESSIONS = {
    "idle": "neutral",
    "listen": "attentive",
    "follow": "attentive",
    "think": "curious",
    "speak": "excited",
    "done": "happy",
    "fail": "sad",
    "stuck": "confused",
    "interrupt": "surprised",
    "confirm": "attentive",
    "pairing": "attentive",
    "muted": "unimpressed",
    "offline": "sleepy",
    "cloud": "sleepy",
    "error": "scared",
}
SLEEPS = {"offline", "cloud"}
BLINKS = {"neutral", "attentive", "curious", "excited", "suspicious", "proud", "shy"}
DRIFTS = {"neutral": (20, 10), "curious": (26, 14), "attentive": (8, 4)}
SINE = [round(math.sin(2 * math.pi * i / 120) * 256) for i in range(120)]
SIN = [round(math.sin(math.radians(d)) * 1024) for d in range(360)]


def expression_for(look: str, since: int, override: str = "") -> str:
    if override:
        return override
    if look in SLEEPS and since >= SLEEP_AFTER:
        return "asleep"
    return STATE_EXPRESSIONS.get(look, "neutral")


def mix(a: int, b: int, k: int) -> int:
    return a + ((b - a) * k) // 256


def mix_eye(a: Eye, b: Eye, k: int) -> Eye:
    return Eye(
        mix(a.x, b.x, k),
        mix(a.y, b.y, k),
        mix(a.half, b.half, k),
        mix(a.rad, b.rad, k),
        mix(a.tilt, b.tilt, k),
    )


def tween(a: Face, b: Face, k: int) -> Face:
    return Face(
        mix_eye(a.left, b.left, k), mix_eye(a.right, b.right, k), mix(a.open, b.open, k)
    )


def shift(eye: Eye, dx: int, dy: int) -> Eye:
    return replace(eye, x=eye.x + dx, y=eye.y + dy)


def animate(name: str, frame: int, level: int) -> Face:
    current = EXPRESSIONS[name]
    dx = dy = 0
    if name in DRIFTS:
        ax, ay = DRIFTS[name]
        dx = (SINE[(frame // 2) % 120] * ax) // 256
        dy = (SINE[(frame // 2 + 30) % 120] * ay) // 256
    if name == "excited":
        dy -= (level * 34) // 1000
    if name == "attentive":
        grow = (level * 10) // 1000
        current = Face(
            replace(current.left, half=current.left.half + grow),
            replace(current.right, half=current.right.half + grow),
        )
    current = Face(
        shift(current.left, dx, dy), shift(current.right, dx, dy), current.open
    )
    cycle = frame % CYCLE
    if name in BLINKS and BLINK_AT <= cycle < BLINK_AT + len(BLINK):
        current = replace(current, open=BLINK[cycle - BLINK_AT])
    return current


def state(
    look: str, previous: str, since: int, frame: int, level: int, override: str = ""
) -> Face:
    name = expression_for(look, since, override)
    target = animate(name, frame, level)
    if not override and look in SLEEPS and SLEEP_AFTER <= since < SLEEP_AFTER + TWEEN:
        return tween(animate("sleepy", frame, level), target, EASE[since - SLEEP_AFTER])
    if since >= TWEEN or not previous or previous not in EXPRESSIONS:
        return target
    return tween(animate(previous, frame, level), target, EASE[max(0, since)])


def rotation(tilt: int) -> tuple[int, int]:
    angle = tilt % 360
    return SIN[angle], SIN[(angle + 90) % 360]


def inside(
    eye: Eye, openness: int, size16: int, dx: np.ndarray, dy: np.ndarray
) -> np.ndarray:
    half = (eye.half * size16) // 256
    rad = (eye.rad * size16) // 256
    s, c = rotation(eye.tilt)
    wx = dx * openness
    wy = dy * 256
    u = wx * c + wy * s
    v = wx * s - wy * c
    limit = half * openness * 1024
    near = v - np.clip(v, -limit, limit)
    reach = rad * openness * 1024
    return u * u + near * near <= reach * reach


def extent(eye: Eye, size16: int) -> int:
    return ((eye.half + eye.rad) * size16) // 256 // 16 + 2


def masks(
    current: Face, r16: int, size16: int, cx: int, cy: int
) -> list[tuple[int, int, np.ndarray]]:
    out = []
    step = 16 // SAMPLES
    openness = max(current.open, CLOSED)
    for eye, inward in ((current.left, CLOSER), (current.right, -CLOSER)):
        ex = cx * 16 + 8 + (eye.x * r16) // 256 + inward
        ey = cy * 16 + 8 + (eye.y * r16) // 256
        reach = extent(eye, size16)
        x0 = ex // 16 - reach
        y0 = ey // 16 - reach
        size = 2 * reach + 1
        offsets = np.arange(SAMPLES) * step + step // 2
        sx = ((np.arange(size) + x0) * 16)[:, None] + offsets[None, :]
        sy = ((np.arange(size) + y0) * 16)[:, None] + offsets[None, :]
        dx = (sx.reshape(-1)[None, :] - ex).astype(np.int64)
        dy = (sy.reshape(-1)[:, None] - ey).astype(np.int64)
        dx, dy = np.broadcast_arrays(dx, dy)
        hit = inside(eye, openness, size16, dx, dy)
        counts = hit.reshape(size, SAMPLES, size, SAMPLES).sum(axis=(1, 3))
        alpha = ((counts * 15 + 8) // 16).astype(np.uint8)
        out.append((x0, y0, alpha))
    return out
