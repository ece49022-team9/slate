import asyncio
import hashlib
import math
import os
import signal
import struct
import subprocess
import sys
import tempfile
import time
from array import array
from collections import Counter, deque
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path

from slate.bluetooth import Bluetooth
from slate.board import BOARD, ROOT, load
from slate.link import BAUD, Link
from slate.st7789 import Faults, St7789
from slate.voice.device import CLOUD, cloud, socket_url

PATCH = ROOT / "sim/qemu.patch"


def qemu_build(patch: Path = PATCH) -> Path:
    digest = hashlib.sha256(patch.read_bytes()).hexdigest()[:12]
    return Path.home() / f"esp/qemu-slate-{digest}/build/qemu-system-xtensa"


QEMU = Path(os.environ.get("SLATE_QEMU", qemu_build()))
BUILD = ROOT / "firmware/.pio/build/sim"
BOOT_APP = (
    Path(os.environ.get("PLATFORMIO_CORE_DIR", Path.home() / ".platformio"))
    / "packages/framework-arduinoespressif32/tools/partitions/boot_app0.bin"
)
IMAGE = ROOT / ".local/board-flash.bin"
SERIAL = ROOT / ".local/board-serial.log"
QEMU_LOG = ROOT / ".local/qemu.log"
WIDTH = HEIGHT = 128
TICK_NS = 1_000_000
LEAD_MS = 200
SETTLE = 5
STALL_SECONDS = 30


def stale_qemu(qemu: Path = QEMU, patch: Path = PATCH) -> str | None:
    checkout = qemu.parent.parent
    if not (checkout / ".git").exists():
        return None
    applied = subprocess.run(
        ["git", "-C", str(checkout), "apply", "--reverse", "--check", str(patch)],
        capture_output=True,
    )
    if applied.returncode:
        return (
            f"slate.breadboard: {checkout} does not carry the current "
            "sim/qemu.patch; run make sim-setup and unset SLATE_QEMU, which "
            f"builds and uses {qemu_build(patch)}"
        )
    sources = [
        checkout / line.removeprefix("+++ b/")
        for line in patch.read_text().splitlines()
        if line.startswith("+++ b/")
    ]
    newest = max((path.stat().st_mtime for path in sources if path.exists()), default=0)
    if qemu.stat().st_mtime < newest:
        return (
            f"slate.breadboard: {qemu} is older than its patched sources; "
            f'run SLATE_QEMU_DIR="{checkout}" make sim-setup'
        )
    return None


@dataclass
class Frame:
    ns: int
    data: bytes

    @property
    def pixels(self) -> tuple[int, ...]:
        return struct.unpack(f">{WIDTH * HEIGHT}H", self.data)


@dataclass
class Ssd1351:
    pins: dict[str, int]
    levels: dict[int, int] = field(default_factory=dict)
    command: int | None = None
    args: list[int] = field(default_factory=list)
    columns: tuple[int, int] = (0, WIDTH - 1)
    rows: tuple[int, int] = (0, HEIGHT - 1)
    offset: int = 0
    ram: bytearray = field(default_factory=lambda: bytearray(WIDTH * HEIGHT * 2))
    frames: deque[Frame] = field(default_factory=lambda: deque(maxlen=300))
    count: int = 0
    width: int = WIDTH
    height: int = HEIGHT

    def level(self, name: str) -> int:
        return self.levels.get(self.pins[name], 0)

    def pin(self, ns: int, gpio: int, level: int) -> None:
        self.levels[gpio] = level
        if gpio == self.pins["reset"] and not level:
            self.command = None

    def spi(self, ns: int, data: bytes) -> None:
        if self.level("cs") or not self.level("reset"):
            return
        if not self.level("dc"):
            for byte in data:
                self.start(byte)
        elif self.command == 0x5C:
            self.write(ns, data)
        else:
            self.args.extend(data)
            self.finish()

    def start(self, command: int) -> None:
        self.command = command
        self.args = []

    def finish(self) -> None:
        if len(self.args) != 2 or self.command not in (0x15, 0x75):
            return
        if self.command == 0x15:
            self.columns = (self.args[0], self.args[1])
        else:
            self.rows = (self.args[0], self.args[1])
        self.offset = 0

    def write(self, ns: int, data: bytes) -> None:
        row_bytes = (self.columns[1] - self.columns[0] + 1) * 2
        window = row_bytes * (self.rows[1] - self.rows[0] + 1)
        while data:
            row, column = divmod(self.offset, row_bytes)
            take = min(len(data), row_bytes - column)
            start = ((self.rows[0] + row) * WIDTH + self.columns[0]) * 2 + column
            self.ram[start : start + take] = data[:take]
            data = data[take:]
            self.offset += take
            if self.offset == window:
                self.offset = 0
                self.frames.append(Frame(ns, bytes(self.ram)))
                self.count += 1


class Breadboard:
    """The parts around the ESP32, run in lockstep with QEMU. Emulated time only
    moves between ticks, and every input is sent in reply to a tick, so the same
    inputs give the same run."""

    def __init__(self, panel: Ssd1351 | St7789, slot: int, rate: int, realtime: bool):
        self.panel = panel
        self.slot = slot
        self.realtime = realtime
        self.now = 0
        self.uart = bytearray()
        self.bluetooth = Bluetooth(self.timeout)
        self.output = bytearray()
        self.audio = bytearray()
        self.echo = bytearray()
        self.echo_gain = 0.0
        self.rate = rate
        self.buffered = 0
        self.frames_drained = 0
        self.lead = rate * 4 * LEAD_MS // 1000
        self.played: list[asyncio.Future] = []
        self.alarms: list[tuple[int, Callable[[], None]]] = []
        self.link = Link(self.uart.extend, SERIAL, self.timeout)
        self.levels: dict[int, int] = {}
        self.toggles: Counter[int] = Counter()
        self.spi_bytes = 0
        self.audio_bytes = 0
        self.speaker_listeners: set[asyncio.Queue[bytes]] = set()
        self.speaker_pcm = bytearray()
        self.speaker_blocks: list[tuple[int, int]] = []
        self.last_tick = time.monotonic()
        self.failure: RuntimeError | None = None
        self.closing = False

    @property
    def oled(self) -> Ssd1351 | St7789:
        return self.panel

    async def wires(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        start = time.monotonic()
        while True:
            kind, ns, size = struct.unpack("<cQH", await reader.readexactly(11))
            payload = await reader.readexactly(size)
            if kind == b"G":
                self.levels[payload[0]] = payload[1]
                self.toggles[payload[0]] += 1
                self.panel.pin(ns, payload[0], payload[1])
            elif kind == b"S":
                self.spi_bytes += size
                self.panel.spi(ns, payload)
            elif kind == b"P":
                self.capture_speaker(ns, payload)
            elif kind == b"H":
                self.bluetooth.feed(payload)
            elif kind == b"O":
                self.output += payload
            elif kind == b"T":
                await self.tick(ns)
                if self.realtime:
                    await asyncio.sleep(max(0, ns / 1e9 - (time.monotonic() - start)))
                writer.write(self.reply())
                await writer.drain()
            else:
                raise RuntimeError(f"slate.breadboard: unknown message {kind!r}")

    def capture_speaker(self, ns: int, payload: bytes) -> None:
        if not self.realtime:
            self.speaker_pcm.extend(payload)
            self.speaker_blocks.append((ns, len(payload)))
        if self.echo_gain:
            self.feed_echo(scale(payload, self.echo_gain))
        for queue in self.speaker_listeners:
            if queue.full():
                while not queue.empty():
                    queue.get_nowait()
            queue.put_nowait(payload)

    def fail(self, message: str) -> None:
        if self.failure is not None or self.closing:
            return
        self.failure = RuntimeError(message)
        print(message, file=sys.stderr, flush=True)
        alarms, self.alarms = self.alarms, []
        for _, callback in alarms:
            callback()
        for future in self.played:
            if not future.done():
                future.set_exception(self.failure)
        self.played.clear()

    async def tick(self, ns: int) -> None:
        self.last_tick = time.monotonic()
        self.now = ns
        self.link.feed(bytes(self.output))
        self.output.clear()
        due = [alarm for alarm in self.alarms if alarm[0] <= ns]
        for alarm in due:
            self.alarms.remove(alarm)
            alarm[1]()
        for _ in range(SETTLE):
            await asyncio.sleep(0)

    def reply(self) -> bytes:
        message = b""
        if self.uart:
            size = min(len(self.uart), BAUD * TICK_NS // 10_000_000_000)
            message += struct.pack("<cH", b"U", size) + self.uart[:size]
            del self.uart[:size]
        if self.bluetooth.output:
            size = min(len(self.bluetooth.output), BAUD * TICK_NS // 10_000_000_000)
            message += struct.pack("<cH", b"h", size) + self.bluetooth.output[:size]
            del self.bluetooth.output[:size]
        if self.audio or self.echo:
            drained = self.rate * self.now // 1_000_000_000
            self.buffered = max(0, self.buffered - (drained - self.frames_drained) * 4)
            self.frames_drained = drained
            room = self.lead - self.buffered
            voice, echo = bytes(self.audio[:room]), bytes(self.echo[:room])
            del self.audio[: len(voice)]
            del self.echo[: len(echo)]
            chunk = mix(voice, echo)
            self.buffered += len(chunk)
            self.audio_bytes += len(chunk)
            message += struct.pack("<cH", b"A", len(chunk)) + chunk
        if not self.audio:
            for future in self.played:
                future.set_result(None)
            self.played.clear()
        return message + b"R\0\0"

    def alarm(self, seconds: float, callback: Callable[[], None]) -> tuple:
        entry = (self.now + round(seconds * 1e9), callback)
        if self.failure is not None:
            asyncio.get_running_loop().call_soon(callback)
            return entry
        self.alarms.append(entry)
        return entry

    async def sleep(self, seconds: float) -> None:
        future = asyncio.get_running_loop().create_future()
        self.alarm(seconds, lambda: future.done() or future.set_result(None))
        await future
        if self.failure is not None:
            raise self.failure

    @asynccontextmanager
    async def timeout(self, seconds: float) -> AsyncIterator[None]:
        task = asyncio.current_task()
        expired = []
        entry = self.alarm(seconds, lambda: (expired.append(True), task.cancel()))
        try:
            yield
        except asyncio.CancelledError:
            if expired and self.failure is not None:
                raise self.failure from None
            if expired:
                raise TimeoutError(f"slate.breadboard: waited {seconds}s") from None
            raise
        finally:
            if entry in self.alarms:
                self.alarms.remove(entry)

    async def speak(self, samples: list[int]) -> None:
        stereo = [0, 0] * len(samples)
        stereo[self.slot :: 2] = samples
        await self.play(struct.pack(f"<{len(stereo)}h", *stereo))

    async def play(self, stereo: bytes) -> None:
        if self.failure is not None:
            raise self.failure
        self.feed(stereo)
        future = asyncio.get_running_loop().create_future()
        self.played.append(future)
        await future

    def feed(self, stereo: bytes) -> None:
        self.audio += stereo

    def feed_echo(self, stereo: bytes) -> None:
        self.echo += stereo
        maximum = self.rate * 4
        if len(self.echo) > maximum:
            del self.echo[: len(self.echo) - maximum]


def mix(first: bytes, second: bytes) -> bytes:
    if not first or not second:
        return first or second
    longer, shorter = sorted((first, second), key=len, reverse=True)
    mixed = array("h", longer)
    for index, sample in enumerate(array("h", shorter)):
        mixed[index] = max(-32768, min(32767, mixed[index] + sample))
    return mixed.tobytes()


def scale(pcm: bytes, gain: float) -> bytes:
    samples = array("h", pcm)
    for index, sample in enumerate(samples):
        samples[index] = max(-32768, min(32767, round(sample * gain)))
    return samples.tobytes()


def tone(hz: float, amplitude: int, seconds: float, rate: int) -> list[int]:
    return [
        round(amplitude * math.sin(2 * math.pi * hz * i / rate))
        for i in range(int(seconds * rate))
    ]


def image_path(environment: str) -> Path:
    if environment == "sim":
        return IMAGE
    return IMAGE.with_name(f"board-flash-{environment}.bin")


def build_image(environment: str = "sim") -> Path:
    build = BUILD.parent / environment
    image = image_path(environment)
    subprocess.run(
        ["make", "firmware", f"FIRMWARE_ENV={environment}"], cwd=ROOT, check=True
    )
    IMAGE.parent.mkdir(exist_ok=True)
    subprocess.run(
        [
            sys.executable,
            "-m",
            "esptool",
            "--chip",
            "esp32",
            "merge-bin",
            "--pad-to-size",
            "4MB",
            "-o",
            str(image),
            "0x1000",
            str(build / "bootloader.bin"),
            "0x8000",
            str(build / "partitions.bin"),
            "0xe000",
            str(BOOT_APP),
            "0x10000",
            str(build / "firmware.bin"),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
    )
    return image


@asynccontextmanager
async def breadboard(
    realtime: bool = False,
    boot_message: str = "slate.state: 0",
    connect_cloud: bool = True,
    provision_cloud: bool = True,
    panel: str = "oled",
    faults: Faults | None = None,
    psram: bool | None = None,
    environment: str | None = None,
    portal_port: int | None = None,
) -> AsyncIterator[Breadboard]:
    if not QEMU.exists():
        raise RuntimeError(f"slate.breadboard: {QEMU} is missing; run make sim-setup")
    if problem := stale_qemu():
        raise RuntimeError(problem)
    environment = environment or ("sim-tft" if panel == "tft" else "sim")
    image = image_path(environment)
    if not image.exists():
        raise RuntimeError(
            f"slate.breadboard: {image} is missing; run build_image({environment!r})"
        )
    board, _ = load(BOARD.with_name("board-prototype.toml"))
    mic = board["device"]["mic"]
    pins = board["device"][panel]["pins"]
    model = St7789(pins, faults or Faults()) if panel == "tft" else Ssd1351(pins)
    if psram is None:
        psram = panel == "tft"
    bench = Breadboard(
        model,
        ["left", "right"].index(mic["slot"]),
        mic["sample_hz"],
        realtime,
    )
    with tempfile.TemporaryDirectory(prefix="slate-board-", dir="/tmp") as directory:
        path = Path(directory) / "wires.sock"
        tasks: list[asyncio.Task] = []

        async def connection(reader, writer) -> None:
            tasks.append(asyncio.current_task())
            try:
                await bench.wires(reader, writer)
            except (asyncio.IncompleteReadError, ConnectionError):
                bench.fail(
                    "slate.breadboard: QEMU closed the wire connection at "
                    f"{bench.now / 1e9:.3f}s emulated; see {QEMU_LOG}"
                )
            finally:
                writer.close()

        async def watchdog() -> None:
            while bench.failure is None:
                await asyncio.sleep(1)
                if process is not None and process.returncode is not None:
                    bench.fail(
                        f"slate.breadboard: QEMU exited with code {process.returncode} "
                        f"at {bench.now / 1e9:.3f}s emulated; see {QEMU_LOG}"
                    )
                stalled = time.monotonic() - bench.last_tick
                if stalled > STALL_SECONDS:
                    bench.fail(
                        f"slate.breadboard: QEMU sent no emulated tick for "
                        f"{stalled:.0f}s of wall time at {bench.now / 1e9:.3f}s "
                        f"emulated; see {QEMU_LOG}"
                    )

        server = await asyncio.start_unix_server(connection, path)
        booted = asyncio.create_task(bench.link.wait_for(boot_message, 30))
        process = None
        guard = asyncio.create_task(watchdog())
        try:
            with QEMU_LOG.open("w") as qemu_log:
                process = await asyncio.create_subprocess_exec(
                    str(QEMU),
                    "-machine",
                    "esp32",
                    *(["-m", "4M"] if psram else []),
                    "-nographic",
                    "-monitor",
                    "none",
                    "-icount",
                    "shift=2,sleep=off",
                    "-seed",
                    "1",
                    "-nic",
                    (
                        f"user,model=open_eth,hostfwd=tcp:127.0.0.1:{portal_port}-:80"
                        if connect_cloud and portal_port
                        else "user,model=open_eth"
                        if connect_cloud
                        else "none"
                    ),
                    "-drive",
                    f"file={image},if=mtd,format=raw",
                    "-chardev",
                    f"socket,id=slate,path={path}",
                    "-serial",
                    "null",
                    "-serial",
                    "null",
                    "-global",
                    f"driver=esp32.i2s,property=sample-rate,value={mic['sample_hz']}",
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=qemu_log,
                    stderr=asyncio.subprocess.STDOUT,
                    start_new_session=True,
                )
            try:
                async with asyncio.timeout(180):
                    await booted
            except TimeoutError:
                raise RuntimeError(
                    f"slate.breadboard: boot timed out at {bench.now / 1e9:.3f}s "
                    f"emulated; see {SERIAL} and {QEMU_LOG}"
                ) from None
            has_cloud = (
                os.environ.get("SLATE_CLOUD_URL")
                or os.environ.get("SLATE_DEVICE_TOKEN")
                or CLOUD.exists()
            )
            if connect_cloud and provision_cloud and has_cloud:
                cloud_url, device_token = cloud()
                network = asyncio.create_task(bench.link.wait_for("slate.net: up", 30))
                bench.link.type("!net eth\n")
                if any(line.startswith("slate.net: up ") for line in bench.link.lines):
                    network.cancel()
                    await asyncio.gather(network, return_exceptions=True)
                else:
                    await network
                bench.link.type(f"!cloud {socket_url(cloud_url)} {device_token}\n")
            yield bench
        finally:
            bench.closing = True
            guard.cancel()
            if process is not None and process.returncode is None:
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGTERM)
                try:
                    async with asyncio.timeout(5):
                        await process.wait()
                except TimeoutError:
                    with suppress(ProcessLookupError):
                        os.killpg(process.pid, signal.SIGKILL)
                    await process.wait()
            booted.cancel()
            await asyncio.gather(guard, return_exceptions=True)
            await asyncio.gather(booted, return_exceptions=True)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            server.close()
            await server.wait_closed()
            bench.link.close()
