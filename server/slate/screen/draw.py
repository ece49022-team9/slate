import numpy as np

from slate.screen.assets import Font, Icon

W, H = 240, 320
F = np.float32


def rgb565(value: int) -> tuple[int, int, int]:
    return (value >> 11) & 31, (value >> 5) & 63, value & 31


def hex565(text: str) -> int:
    text = text.lstrip("#")
    r, g, b = int(text[0:2], 16), int(text[2:4], 16), int(text[4:6], 16)
    return ((r >> 3) << 11) | ((g >> 2) << 5) | (b >> 3)


def from24(color: int) -> int:
    return ((color >> 19) << 11) | (((color >> 10) & 63) << 5) | ((color >> 3) & 31)


def scale565(color: int, percent: int) -> int:
    r, g, b = rgb565(color)
    r, g, b = ((c * percent + 50) // 100 for c in (r, g, b))
    return (r << 11) | (g << 5) | b


def rrect_mask(width: int, height: int, r16: int) -> np.ndarray:
    r16 = min(r16, 8 * min(width, height))
    samples = (np.arange(width * 8) * 2 + 1).astype(np.int64)
    rows = (np.arange(height * 8) * 2 + 1).astype(np.int64)
    x = samples[None, :]
    y = rows[:, None]
    w16, h16 = width * 16, height * 16
    cx = np.where(x < r16, r16, np.where(x > w16 - r16, w16 - r16, x))
    cy = np.where(y < r16, r16, np.where(y > h16 - r16, h16 - r16, y))
    inside = (x - cx) ** 2 + (y - cy) ** 2 <= r16 * r16
    counts = inside.reshape(height, 8, width, 8).sum(axis=(1, 3))
    return ((counts * 15 + 32) // 64).astype(np.uint8)


def atan16(dy: np.ndarray, dx: np.ndarray, table: list[int]) -> np.ndarray:
    ax, ay = np.abs(dx), np.abs(dy)
    big = np.maximum(ax, ay)
    small = np.minimum(ax, ay)
    safe = np.where(big == 0, 1, big)
    index = (small * 256 + safe // 2) // safe
    base = np.asarray(table, np.int64)[index]
    angle = np.where(ay > ax, 1440 - base, base)
    angle = np.where(dx < 0, 2880 - angle, angle)
    angle = np.where(dy < 0, 5760 - angle, angle)
    return np.where(big == 0, 0, angle % 5760)


class Canvas:
    def __init__(self):
        self.r = np.zeros((H, W), np.int32)
        self.g = np.zeros((H, W), np.int32)
        self.b = np.zeros((H, W), np.int32)
        self.texts: list[tuple[str, int, int, int, int]] = []
        self.regions: list[tuple[str, int, int, int, int]] = []

    def mark(self, name: str, x: int, y: int, w: int, h: int) -> None:
        self.regions.append((name, x, y, w, h))

    def fill(self, x: int, y: int, w: int, h: int, color: int) -> None:
        x0, y0, x1, y1 = max(0, x), max(0, y), min(W, x + w), min(H, y + h)
        if x1 <= x0 or y1 <= y0:
            return
        r, g, b = rgb565(color)
        self.r[y0:y1, x0:x1] = r
        self.g[y0:y1, x0:x1] = g
        self.b[y0:y1, x0:x1] = b

    def blend(self, x: int, y: int, alpha: np.ndarray, levels: int, color: int) -> None:
        h, w = alpha.shape
        x0, y0 = max(0, x), max(0, y)
        x1, y1 = min(W, x + w), min(H, y + h)
        if x1 <= x0 or y1 <= y0:
            return
        a = alpha[y0 - y : y1 - y, x0 - x : x1 - x].astype(np.int32)
        for plane, value in zip((self.r, self.g, self.b), rgb565(color), strict=True):
            region = plane[y0:y1, x0:x1]
            region += ((value - region) * a + levels // 2) // levels

    def rrect(self, x: int, y: int, w: int, h: int, r16: int, color: int) -> None:
        if w > 0 and h > 0:
            self.blend(x, y, rrect_mask(w, h, r16), 15, color)

    def icon(self, x: int, y: int, icon: Icon, colors: dict[int, int | None]) -> int:
        for mask, role in icon.layers:
            color = colors.get(role)
            if color is not None:
                self.blend(x, y, mask, 15, color)
        return icon.width

    def text(self, font: Font, x: int, top: int, text: str, color: int) -> int:
        pen16 = x * 16
        base = top + font.ascent
        box = [10**6, 10**6, -1, -1]
        for ch in text:
            glyph = font.glyphs.get(ch)
            if glyph is None:
                continue
            if glyph.mask.size:
                gx, gy = pen16 // 16 + glyph.x, base + glyph.y
                self.blend(gx, gy, glyph.mask, font.levels, color)
                h, w = glyph.mask.shape
                box = [
                    min(box[0], gx),
                    min(box[1], gy),
                    max(box[2], gx + w),
                    max(box[3], gy + h),
                ]
            pen16 += glyph.advance16
        if box[2] >= 0:
            self.texts.append((text, *box))
        return pen16 // 16

    def orb(
        self,
        cx: int,
        cy: int,
        color: int,
        radius,
        scale,
        cap: int,
        hollow: bool = False,
        dim=1.0,
    ) -> tuple[np.float32, int, np.float32]:
        radius, scale, dim = F(radius), F(scale), F(dim)
        if F(F(radius + F(12.0)) * scale) > F(cap - 2):
            scale = F(F(cap - 2) / F(radius + F(12.0)))
        core_r = F(radius * scale)
        halo_r = F(F(radius + F(12.0)) * scale)
        half = min(cap, int(np.ceil(halo_r)) + 1)
        ys = np.arange(cy + 1 - half, cy + 1 + half)
        xs = np.arange(cx + 1 - half, cx + 1 + half)
        dy = ys.astype(F)[:, None] - F(0.5) * F(2 * cy + 1)
        dx = xs.astype(F)[None, :] - F(0.5) * F(2 * cx + 1)
        squared = dx * dx + dy * dy
        core = np.maximum(F(0), F(1) - squared * (F(1) / F(core_r * core_r)))
        halo = np.maximum(F(0), F(1) - squared * (F(1) / F(halo_r * halo_r)))
        if hollow:
            distance = np.sqrt(squared)
            ring = np.clip(
                F(1.6) - np.abs(F(distance - core_r) + F(2.0)) / F(1.4), F(0), F(1)
            )
            intensity = np.minimum(F(1), ring + F(0.1) * halo * halo)
        else:
            edge = np.minimum(F(1), core * F(4))
            intensity = np.minimum(
                F(1),
                edge * edge * (F(3) - F(2) * edge) * (F(0.55) + F(0.45) * core)
                + F(0.18) * halo * halo,
            )
        intensity = intensity * dim
        r, g, b = rgb565(color)
        y0, x0 = cy + 1 - half, cx + 1 - half
        for plane, value in zip((self.r, self.g, self.b), (r, g, b), strict=True):
            plane[y0 : y0 + 2 * half, x0 : x0 + 2 * half] = (
                F(value) * intensity + F(0.5)
            ).astype(np.int32)
        self.mark("orb", x0, y0, 2 * half, 2 * half)
        return core_r, half, scale

    def arc(
        self,
        cx: int,
        cy: int,
        radius,
        thickness,
        start16: int,
        sweep16: int,
        color: int,
        table: list[int],
        tail: bool = True,
        dashes: int = 0,
    ) -> None:
        radius, thickness = F(radius), F(thickness)
        half = int(np.ceil(F(radius + thickness))) + 2
        ys = np.arange(cy - half, cy + half + 1)
        xs = np.arange(cx - half, cx + half + 1)
        dy = (ys - cy)[:, None].astype(np.int64) + np.zeros((1, len(xs)), np.int64)
        dx = (xs - cx)[None, :].astype(np.int64) + np.zeros((len(ys), 1), np.int64)
        distance = np.sqrt((dx * dx + dy * dy).astype(F))
        radial = np.clip(
            F(thickness * F(0.5)) + F(0.5) - np.abs(distance - radius), F(0), F(1)
        )
        angle = atan16(dy, dx, table)
        relative = (angle - start16) % 5760
        inside = relative <= sweep16
        if dashes:
            segment = 5760 // dashes
            inside &= (relative % segment) * 100 < segment * 62
        if tail:
            along = relative.astype(F) / F(max(sweep16, 1))
        else:
            along = np.ones_like(radial)
        alpha = np.where(inside, radial * along, F(0))
        a4 = (alpha * F(15) + F(0.5)).astype(np.uint8)
        self.blend(cx - half, cy - half, a4, 15, color)
        self.mark("ring", cx - half, cy - half, 2 * half + 1, 2 * half + 1)

    def pixels(self) -> np.ndarray:
        return ((self.r << 11) | (self.g << 5) | self.b).astype(np.uint16)


def rgb888(view: np.ndarray) -> np.ndarray:
    v = view.astype(np.uint32)
    r, g, b = (v >> 11) & 31, (v >> 5) & 63, v & 31
    return np.dstack(
        [(r << 3) | (r >> 2), (g << 2) | (g >> 4), (b << 3) | (b >> 2)]
    ).astype(np.uint8)


PLOT_SCALE = 1000
AREA_LEVELS = 64


def plot_x16(n: int, pw: int) -> list[int]:
    return [8 + (i * (pw - 1) * 16) // (n - 1) for i in range(n)]


def plot_y16(points: list[int], ph: int) -> list[int]:
    return [8 + ((PLOT_SCALE - p) * (ph - 1) * 16) // PLOT_SCALE for p in points]


def plot_at(xs: list[int], ys: list[int], x: int) -> int:
    x = min(max(x, xs[0]), xs[-1])
    j = 0
    while j < len(xs) - 2 and xs[j + 1] <= x:
        j += 1
    if xs[j + 1] == xs[j]:
        return ys[j]
    return ys[j] + ((ys[j + 1] - ys[j]) * (x - xs[j])) // (xs[j + 1] - xs[j])


def plot_columns(points: list[int], pw: int, ph: int) -> tuple[list[int], list[int]]:
    xs = plot_x16(len(points), pw)
    ys = plot_y16(points, ph)
    lows, highs = [], []
    j = 0
    for c in range(pw):
        left, right = c * 16, c * 16 + 16
        values = [plot_at(xs, ys, left), plot_at(xs, ys, right)]
        while j < len(xs) and xs[j] < left:
            j += 1
        k = j
        while k < len(xs) and xs[k] <= right:
            values.append(ys[k])
            k += 1
        lows.append(min(values))
        highs.append(max(values))
    return lows, highs


def plot_row(value: int, ph: int) -> int:
    return plot_y16([value], ph)[0] // 16


def plot_layers(
    points: list[int],
    pw: int,
    ph: int,
    half16: int,
    area: tuple[int, int] | None,
    base: int | None,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    lows, highs = plot_columns(points, pw, ph)
    rows = np.arange(ph, dtype=np.int64)[:, None] * 16
    low = np.asarray(lows, np.int64)[None, :] - half16
    high = np.asarray(highs, np.int64)[None, :] + half16
    cover = np.clip(np.minimum(rows + 16, high) - np.maximum(rows, low), 0, 16)
    line = (cover * 15 + 8) // 16
    fill = np.zeros((ph, pw), np.int64)
    if area is not None:
        top, bottom = area
        center = (np.asarray(lows, np.int64) + np.asarray(highs, np.int64)) // 2
        below = np.clip(rows + 16 - center[None, :], 0, 16)
        r = np.arange(ph, dtype=np.int64)[:, None]
        span = max(ph - 1, 1)
        grad = (top * (ph - 1 - r) + bottom * r) // span
        fill = grad * below // 16
    dash = np.zeros((ph, pw), np.int64)
    if base is not None:
        row = plot_row(base, ph)
        columns = (np.arange(pw) // 4) % 2 == 0
        dash[row, columns] = 15
    return dash, fill, line


def apply(plane: np.ndarray, value: int, alpha: np.ndarray, levels: int) -> None:
    plane += np.where(
        alpha > 0, ((value - plane) * alpha + levels // 2) // levels, 0
    ).astype(plane.dtype)


def blend_rect(cv, x: int, y: int, alpha: np.ndarray, levels: int, color: int) -> None:
    h, w = alpha.shape
    x0, y0, x1, y1 = max(0, x), max(0, y), min(W, x + w), min(H, y + h)
    if x1 <= x0 or y1 <= y0:
        return
    a = alpha[y0 - y : y1 - y, x0 - x : x1 - x].astype(np.int64)
    for plane, value in zip((cv.r, cv.g, cv.b), rgb565(color), strict=True):
        region = plane[y0:y1, x0:x1].astype(np.int64)
        apply(region, value, a, levels)
        plane[y0:y1, x0:x1] = region


def plot(
    cv,
    x: int,
    y: int,
    pw: int,
    ph: int,
    points: list[int],
    color: int,
    half16: int,
    area: tuple[int, int, int] | None = None,
    base: tuple[int, int] | None = None,
) -> None:
    dash, fill, line = plot_layers(
        points,
        pw,
        ph,
        half16,
        None if area is None else (area[1], area[2]),
        None if base is None else base[0],
    )
    if base is not None:
        blend_rect(cv, x, y, dash, 15, base[1])
    if area is not None:
        blend_rect(cv, x, y, fill, AREA_LEVELS, area[0])
    blend_rect(cv, x, y, line, 15, color)
    cv.mark("plot", x, y, pw, ph)


def shade(cv, x: int, y: int, w: int, h: int, a0: int, a1: int, color: int) -> None:
    r = np.arange(h, dtype=np.int64)[:, None]
    span = max(h - 1, 1)
    alpha = (a0 * (h - 1 - r) + a1 * r) // span + np.zeros((1, w), np.int64)
    blend_rect(cv, x, y, alpha, AREA_LEVELS, color)


def bitmap(
    cv,
    x: int,
    y: int,
    palette: list[int],
    indices: np.ndarray,
    scale: int,
    clear: int | None,
    r16: int,
    clip: tuple[int, int, int, int],
) -> None:
    h, w = indices.shape
    dw, dh = w * scale, h * scale
    x0, y0 = max(x, clip[0], 0), max(y, clip[1], 0)
    x1, y1 = min(x + dw, clip[2], W), min(y + dh, clip[3], H)
    if x1 <= x0 or y1 <= y0:
        return
    big = np.repeat(np.repeat(indices.astype(np.int64), scale, 0), scale, 1)
    part = big[y0 - y : y1 - y, x0 - x : x1 - x]
    if r16:
        cover = rrect_mask(dw, dh, r16)[y0 - y : y1 - y, x0 - x : x1 - x]
    else:
        cover = np.full(part.shape, 15, np.uint8)
    if clear is not None:
        cover = np.where(part == clear, 0, cover)
    colors = np.asarray(palette + [0] * (256 - len(palette)), np.int64)[part]
    for shift, mask, plane in ((11, 31, cv.r), (5, 63, cv.g), (0, 31, cv.b)):
        value = (colors >> shift) & mask
        region = plane[y0:y1, x0:x1].astype(np.int64)
        a = cover.astype(np.int64)
        region += np.where(a > 0, ((value - region) * a + 7) // 15, 0)
        plane[y0:y1, x0:x1] = region
    cv.mark("bitmap", x0, y0, x1 - x0, y1 - y0)
