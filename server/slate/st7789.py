import struct
import sys
import zlib
from collections import Counter, deque
from dataclasses import dataclass, field

import numpy as np

COLUMNS = 240
ROWS = 320
WIDTH = 240
HEIGHT = 320
READY_NS = 5_000_000
SLEEP_NS = 120_000_000
RESET_MIN_NS = 10_000
MADCTL_MY = 0x80
MADCTL_MX = 0x40
MADCTL_MV = 0x20
MADCTL_BGR = 0x08

NAMES = {
    0x00: "NOP",
    0x01: "SWRESET",
    0x10: "SLPIN",
    0x11: "SLPOUT",
    0x12: "PTLON",
    0x13: "NORON",
    0x20: "INVOFF",
    0x21: "INVON",
    0x26: "GAMSET",
    0x28: "DISPOFF",
    0x29: "DISPON",
    0x2A: "CASET",
    0x2B: "RASET",
    0x2C: "RAMWR",
    0x30: "PTLAR",
    0x33: "VSCRDEF",
    0x34: "TEOFF",
    0x35: "TEON",
    0x36: "MADCTL",
    0x37: "VSCSAD",
    0x38: "IDMOFF",
    0x39: "IDMON",
    0x3A: "COLMOD",
    0x3C: "RAMWRC",
    0xB0: "RAMCTRL",
    0xB2: "PORCTRL",
    0xB7: "GCTRL",
    0xBB: "VCOMS",
    0xC0: "LCMCTRL",
    0xC2: "VDVVRHEN",
    0xC3: "VRHS",
    0xC4: "VDVS",
    0xC6: "FRCTRL2",
    0xD0: "PWCTRL1",
    0xE0: "PVGAMCTRL",
    0xE1: "NVGAMCTRL",
    0xE4: "GATECTRL",
}
READS = {0x04, 0x09, 0x0A, 0x0B, 0x0C, 0x0D, 0x0E, 0x0F, 0x2E, 0x3E, 0x45, 0x52, 0x54}
PARAMETERS = {0x2A: 4, 0x2B: 4, 0x36: 1, 0x3A: 1}
PLAIN = {0x00, 0x01, 0x10, 0x11, 0x13, 0x20, 0x21, 0x28, 0x29, 0x38, 0x39}
WRITES = {0x2C, 0x3C}
PULLED = {"cs": 1, "reset": 1, "dc": 0}


def name(command: int) -> str:
    return f"0x{command:02X} {NAMES.get(command, 'unknown')}"


@dataclass(frozen=True)
class Faults:
    madctl_xor: int = 0
    invert_xor: bool = False
    swapped: tuple[str, str] | None = None
    cs_connected: bool = True


@dataclass
class Write:
    ns: int
    command: int
    columns: tuple[int, int]
    rows: tuple[int, int]
    madctl: int
    bytes_before: int
    pixels: int = 0
    dropped: int = 0
    first_ns: int | None = None
    last_ns: int | None = None
    data_bytes: int = 0
    last_batch: int = 0

    @property
    def width(self) -> int:
        return self.columns[1] - self.columns[0] + 1

    @property
    def height(self) -> int:
        return self.rows[1] - self.rows[0] + 1

    @property
    def rect(self) -> tuple[int, int, int, int]:
        return self.columns[0], self.rows[0], self.width, self.height

    @property
    def complete(self) -> bool:
        return self.pixels >= self.width * self.height > 0

    @property
    def bits_per_second(self) -> float | None:
        if (
            self.first_ns is None
            or self.last_ns is None
            or self.last_ns <= self.first_ns
        ):
            return None
        return (
            (self.data_bytes - self.last_batch) * 8e9 / (self.last_ns - self.first_ns)
        )


@dataclass
class Issue:
    ns: int
    message: str


@dataclass
class TftFrame:
    ns: int
    view: np.ndarray
    width: int = WIDTH
    height: int = HEIGHT

    @property
    def pixels(self) -> tuple[int, ...]:
        return tuple(int(value) for value in self.view.ravel())

    @property
    def data(self) -> bytes:
        return self.view.astype(">u2").tobytes()

    def rgb(self) -> np.ndarray:
        return rgb888(self.view)

    def png(self) -> bytes:
        return png(self.rgb())


def rgb888(view: np.ndarray) -> np.ndarray:
    view = view.astype(np.uint32)
    r = (view >> 11) & 31
    g = (view >> 5) & 63
    b = view & 31
    return np.stack(
        [(r << 3) | (r >> 2), (g << 2) | (g >> 4), (b << 3) | (b >> 2)], axis=-1
    ).astype(np.uint8)


def png(rgb: np.ndarray) -> bytes:
    height, width, _ = rgb.shape
    rows = np.concatenate(
        [np.zeros((height, 1), np.uint8), rgb.reshape(height, width * 3)], axis=1
    )

    def chunk(kind: bytes, value: bytes) -> bytes:
        crc = struct.pack(">I", zlib.crc32(kind + value))
        return struct.pack(">I", len(value)) + kind + value + crc

    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(rows.tobytes()))
        + chunk(b"IEND", b"")
    )


@dataclass
class St7789:
    pins: dict[str, int]
    faults: Faults = field(default_factory=Faults)
    seed: int = 4311
    levels: dict[int, int] = field(default_factory=dict)
    frames: deque[TftFrame] = field(default_factory=lambda: deque(maxlen=240))
    writes: deque[Write] = field(default_factory=lambda: deque(maxlen=50_000))
    issues: deque[Issue] = field(default_factory=lambda: deque(maxlen=2000))
    issue_counts: Counter[str] = field(default_factory=Counter)
    log: deque[tuple[int, int, list[int]]] = field(
        default_factory=lambda: deque(maxlen=20_000)
    )
    count: int = 0
    bytes_in: int = 0
    bytes_ignored: int = 0
    commands: int = 0
    resets: int = 0
    width: int = WIDTH
    height: int = HEIGHT

    def __post_init__(self) -> None:
        self.rewire(self.faults)
        rng = np.random.default_rng(self.seed)
        self.gram = rng.integers(0, 1 << 16, (ROWS, COLUMNS), dtype=np.uint16)
        self.reset_fell: int | None = None
        self.pending = b""
        self.dirty = False
        self.write: Write | None = None
        self.reported: set[str] = set()
        self.registers(0)
        self.ready_ns = 0
        self.sleep_out_ns = SLEEP_NS

    def rewire(self, faults: Faults) -> None:
        self.faults = faults
        wire: dict[str, int | None] = {
            key: self.pins[key] for key in ("cs", "dc", "reset")
        }
        if faults.swapped:
            first, second = faults.swapped
            wire[first], wire[second] = wire[second], wire[first]
        if not faults.cs_connected:
            wire["cs"] = None
        self.wire = wire

    def registers(self, ns: int) -> None:
        self.sleeping = True
        self.display_on = False
        self.inverted = False
        self.idle = False
        self.partial = False
        self.madctl = 0
        self.colmod = 0x66
        self.columns = (0, COLUMNS - 1)
        self.rows = (0, ROWS - 1)
        self.command: int | None = None
        self.args: list[int] = []
        self.offset = 0
        self.pending = b""
        self.slept_out_ns = -SLEEP_NS
        self.write = None

    def flag(self, ns: int, message: str, key: str | None = None) -> None:
        self.issues.append(Issue(ns, message))
        key = key or message
        self.issue_counts[key] += 1
        if key not in self.reported:
            self.reported.add(key)
            print(f"slate.st7789: {ns / 1e6:.3f} ms: {message}", file=sys.stderr)

    def level(self, pin: str) -> int:
        gpio = self.wire[pin]
        if gpio is None:
            return PULLED[pin]
        return self.levels.get(gpio, PULLED[pin])

    def pin(self, ns: int, gpio: int, level: int) -> None:
        before = {key: self.level(key) for key in self.wire}
        self.levels[gpio] = level
        after = {key: self.level(key) for key in self.wire}
        if before["reset"] and not after["reset"]:
            self.reset_fell = ns
            self.snapshot(ns)
        elif not before["reset"] and after["reset"]:
            self.release_reset(ns)
        if not before["cs"] and after["cs"]:
            self.end_transaction(ns)

    def release_reset(self, ns: int) -> None:
        fell = self.reset_fell if self.reset_fell is not None else ns
        width = ns - fell
        self.reset_fell = None
        if width < RESET_MIN_NS:
            self.flag(
                ns,
                f"reset pulse of {width / 1e3:.1f} us is shorter than the datasheet's "
                "10 us minimum; the model does not reset",
                "short reset",
            )
            self.snapshot(ns)
            return
        self.resets += 1
        self.end_write(ns)
        self.registers(ns)
        self.ready_ns = ns + READY_NS
        self.sleep_out_ns = ns + SLEEP_NS
        self.snapshot(ns)

    def end_transaction(self, ns: int) -> None:
        if self.dirty:
            self.snapshot(ns)

    def spi(self, ns: int, data: bytes) -> None:
        if self.level("cs") or not self.level("reset"):
            self.bytes_ignored += len(data)
            return
        self.bytes_in += len(data)
        if not self.level("dc"):
            for byte in data:
                self.start(ns, byte)
        else:
            self.parameter(ns, data)

    def start(self, ns: int, command: int) -> None:
        self.finish(ns)
        if ns < self.ready_ns:
            self.flag(
                ns,
                f"{name(command)} arrived "
                f"{(ns - self.ready_ns + READY_NS) / 1e6:.2f} ms "
                "after reset; the ST7789 ignores commands for 5 ms",
                f"early {command}",
            )
            self.command = None
            return
        self.commands += 1
        self.command = command
        self.args = []
        self.log.append((ns, command, self.args))
        if command in READS:
            self.flag(
                ns,
                f"{name(command)} is a read; the 4311 wiring has no panel MISO, "
                "so nothing answers",
            )
        elif command in WRITES:
            self.begin_write(ns, command)
        elif command in PLAIN:
            self.execute(ns, command)
        elif command not in PARAMETERS:
            self.flag(
                ns,
                f"{name(command)} is not implemented by the model; the real panel "
                "may change in ways the sim does not show",
                f"unknown {command}",
            )

    def finish(self, ns: int) -> None:
        if self.command in WRITES:
            self.end_write(ns)
        elif self.command in PARAMETERS and len(self.args) < PARAMETERS[self.command]:
            self.flag(
                ns,
                f"{name(self.command)} got {len(self.args)} of "
                f"{PARAMETERS[self.command]} "
                "parameters before the next command",
            )

    def parameter(self, ns: int, data: bytes) -> None:
        command = self.command
        if command in WRITES:
            self.pixels(ns, data)
            return
        if command is None:
            self.flag(
                ns,
                f"{len(data)} data bytes with no command in progress were dropped",
                "orphan data",
            )
            return
        if command not in PARAMETERS:
            if command in PLAIN:
                self.flag(
                    ns,
                    f"{name(command)} takes no parameters but got {len(data)} bytes",
                    f"extra {command}",
                )
            return
        for byte in data:
            if len(self.args) == PARAMETERS[command]:
                self.flag(
                    ns,
                    f"{name(command)} got more than {PARAMETERS[command]} parameters",
                    f"extra {command}",
                )
                return
            self.args.append(byte)
            self.apply(ns, command, self.args)

    def apply(self, ns: int, command: int, args: list[int]) -> None:
        if command in (0x2A, 0x2B) and len(args) in (2, 4):
            current = self.columns if command == 0x2A else self.rows
            value = (args[-2] << 8) | args[-1]
            span = (value, current[1]) if len(args) == 2 else (current[0], value)
            if command == 0x2A:
                self.columns = span
            else:
                self.rows = span
        elif command == 0x36:
            before = self.madctl
            self.madctl = args[0] ^ self.faults.madctl_xor
            if (before ^ self.madctl) & MADCTL_BGR:
                self.snapshot(ns)
        elif command == 0x3A:
            self.colmod = args[0]
            if args[0] & 7 not in (5, 6):
                self.flag(
                    ns,
                    f"COLMOD 0x{args[0]:02X} selects a pixel format the model does "
                    "not implement; only 16 and 18 bit are modeled",
                )

    def execute(self, ns: int, command: int) -> None:
        if command == 0x01:
            self.end_write(ns)
            self.registers(ns)
            self.ready_ns = ns + READY_NS
            self.sleep_out_ns = ns + SLEEP_NS
        elif command == 0x10:
            if ns - self.slept_out_ns < SLEEP_NS:
                self.flag(
                    ns,
                    f"SLPIN {(ns - self.slept_out_ns) / 1e6:.1f} ms after SLPOUT; "
                    "the datasheet needs 120 ms, so the model ignores it",
                )
                return
            self.sleeping = True
            self.ready_ns = ns + READY_NS
        elif command == 0x11:
            if ns < self.sleep_out_ns:
                self.flag(
                    ns,
                    f"SLPOUT {(SLEEP_NS - (self.sleep_out_ns - ns)) / 1e6:.1f} ms "
                    "after reset; the datasheet needs 120 ms, so the model ignores "
                    "it and the panel stays asleep",
                )
                return
            self.sleeping = False
            self.slept_out_ns = ns
            self.ready_ns = ns + READY_NS
        elif command == 0x13:
            self.partial = False
        elif command == 0x20:
            self.inverted = False
        elif command == 0x21:
            self.inverted = True
        elif command == 0x28:
            self.display_on = False
        elif command == 0x29:
            self.display_on = True
        elif command == 0x38:
            self.idle = False
        elif command == 0x39:
            self.idle = True
        self.snapshot(ns)

    def begin_write(self, ns: int, command: int) -> None:
        if command == 0x2C:
            self.offset = 0
        self.pending = b""
        self.write = Write(
            ns, command, self.columns, self.rows, self.madctl, self.bytes_in - 1
        )
        self.writes.append(self.write)
        limit_x, limit_y = (
            (ROWS, COLUMNS) if self.madctl & MADCTL_MV else (COLUMNS, ROWS)
        )
        if self.columns[0] > self.columns[1] or self.rows[0] > self.rows[1]:
            self.flag(
                ns,
                f"RAMWR window columns {self.columns} rows {self.rows} has a start "
                "after its end; the panel stores nothing",
            )
        elif self.columns[1] >= limit_x or self.rows[1] >= limit_y:
            self.flag(
                ns,
                f"RAMWR window columns {self.columns} rows {self.rows} reaches "
                f"past the "
                f"{limit_x}x{limit_y} memory for MADCTL 0x{self.madctl:02X}; "
                "those pixels are dropped",
                f"window {self.columns} {self.rows} {self.madctl}",
            )

    def end_write(self, ns: int) -> None:
        write = self.write
        self.write = None
        if write is None:
            return
        size = write.width * write.height
        if write.width <= 0 or write.height <= 0:
            return
        if write.pixels and not write.complete and write.pixels % size:
            self.flag(
                ns,
                f"RAMWR stopped after {write.pixels} of "
                f"{write.width * write.height} pixels "
                f"for window {write.rect}",
                f"partial {write.rect}",
            )

    def pixels(self, ns: int, data: bytes) -> None:
        write = self.write
        if write is None:
            return
        size = 3 if self.colmod & 7 == 6 else 2
        buffer = self.pending + data
        count = len(buffer) // size
        self.pending = buffer[count * size :]
        if write.first_ns is None:
            write.first_ns = ns
        write.last_ns = ns
        write.data_bytes += len(data)
        write.last_batch = len(data)
        if not count:
            return
        raw = np.frombuffer(buffer[: count * size], np.uint8).reshape(count, size)
        if size == 2:
            values = (raw[:, 0].astype(np.uint16) << 8) | raw[:, 1]
        else:
            r, g, b = (raw[:, i].astype(np.uint16) >> 2 for i in range(3))
            values = ((r >> 1) << 11) | (g << 5) | (b >> 1)
        x0, x1 = self.columns
        y0, y1 = self.rows
        width, height = x1 - x0 + 1, y1 - y0 + 1
        write.pixels += count
        self.dirty = True
        if width <= 0 or height <= 0:
            write.dropped += count
            return
        index = (self.offset + np.arange(count)) % (width * height)
        self.offset = (self.offset + count) % (width * height)
        x = x0 + index % width
        y = y0 + index // width
        column, row = (y, x) if self.madctl & MADCTL_MV else (x, y)
        if self.madctl & MADCTL_MX:
            column = COLUMNS - 1 - column
        if self.madctl & MADCTL_MY:
            row = ROWS - 1 - row
        inside = (column >= 0) & (column < COLUMNS) & (row >= 0) & (row < ROWS)
        write.dropped += int(count - inside.sum())
        self.gram[row[inside], column[inside]] = values[inside]

    def snapshot(self, ns: int) -> None:
        self.dirty = False
        self.frames.append(TftFrame(ns, self.glass()))
        self.count += 1

    def glass(self) -> np.ndarray:
        if self.sleeping or not self.display_on or self.reset_fell is not None:
            return np.zeros((HEIGHT, WIDTH), np.uint16)
        view = self.gram[::-1, ::-1].copy()
        if self.inverted == self.faults.invert_xor:
            view = ~view
        if self.madctl & MADCTL_BGR:
            view = ((view & 0x1F) << 11) | (view & 0x07E0) | (view >> 11)
        if self.idle:
            view = (
                np.where(view & 0x8000, 0xF800, 0)
                | np.where(view & 0x0400, 0x07E0, 0)
                | np.where(view & 0x0010, 0x001F, 0)
            )
        return view.astype(np.uint16)

    def view_rect(self, write: Write) -> tuple[int, int, int, int]:
        x0, x1 = write.columns
        y0, y1 = write.rows
        corners = []
        for x, y in ((x0, y0), (x1, y1)):
            column, row = (y, x) if write.madctl & MADCTL_MV else (x, y)
            if write.madctl & MADCTL_MX:
                column = COLUMNS - 1 - column
            if write.madctl & MADCTL_MY:
                row = ROWS - 1 - row
            corners.append((COLUMNS - 1 - column, ROWS - 1 - row))
        left, right = sorted(c[0] for c in corners)
        top, bottom = sorted(c[1] for c in corners)
        return left, top, right - left + 1, bottom - top + 1
