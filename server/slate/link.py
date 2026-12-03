import asyncio
from collections.abc import Callable
from pathlib import Path

import serial_asyncio_fast

from slate import screen_frame
from slate.screen_frame import ScreenFrame

BAUD = 921_600


class Link:
    """The firmware's serial port: text lines, plus audio frames marked by a zero
    byte and a little-endian length."""

    def __init__(
        self,
        send: Callable[[bytes], object],
        log: Path,
        timeout: Callable = asyncio.timeout,
    ):
        self.send = send
        self.timeout = timeout
        self.lines: list[str] = []
        self.audio: asyncio.Queue[bytes] = asyncio.Queue()
        self.buffer = bytearray()
        self.text = bytearray()
        self.waiters: list[tuple[str, asyncio.Future]] = []
        self.screen: ScreenFrame | None = None
        self.screens = 0
        self.screen_errors: list[str] = []
        self.screen_waiters: list[asyncio.Future] = []
        log.parent.mkdir(exist_ok=True)
        self.log = log.open("w")

    def feed(self, data: bytes) -> None:
        buffer = self.buffer
        buffer += data
        while buffer:
            if buffer[0] == 0:
                if len(buffer) < 3:
                    return
                size = buffer[1] | buffer[2] << 8
                if not size:
                    del buffer[:1]
                    continue
                if len(buffer) < 3 + size:
                    return
                self.audio.put_nowait(bytes(buffer[3 : 3 + size]))
                del buffer[: 3 + size]
                continue
            if buffer[0] == 1:
                scan = screen_frame.scan(buffer)
                if scan.kind == "more":
                    return
                del buffer[: scan.size]
                if scan.frame is not None:
                    self.screen_frame(scan.frame)
                elif scan.error is not None:
                    self.screen_error(scan.error)
                continue
            stops = [
                i
                for i in (buffer.find(0), buffer.find(1), buffer.find(b"\n"))
                if i >= 0
            ]
            end = min(stops, default=len(buffer))
            self.text += buffer[:end]
            del buffer[:end]
            if buffer[:1] == b"\n":
                del buffer[:1]
                self.line(self.text.decode(errors="replace").rstrip("\r"))
                self.text.clear()

    def line(self, line: str) -> None:
        self.lines.append(line)
        self.log.write(line + "\n")
        self.log.flush()
        for waiter in [waiter for waiter in self.waiters if waiter[0] in line]:
            self.waiters.remove(waiter)
            if not waiter[1].done():
                waiter[1].set_result(line)

    def screen_frame(self, frame: ScreenFrame) -> None:
        self.screen = frame
        self.screens += 1
        self.log.write(
            f"host: screen frame {frame.frame} {frame.width}x{frame.height} "
            f"{frame.format_name} {frame.wire_bytes} bytes\n"
        )
        self.log.flush()
        waiters, self.screen_waiters = self.screen_waiters, []
        for waiter in waiters:
            if not waiter.done():
                waiter.set_result(frame)

    def screen_error(self, error: str) -> None:
        self.screen_errors.append(error)
        self.log.write(f"host: dropped a damaged screen frame: {error}\n")
        self.log.flush()

    def request_screen(self) -> None:
        self.send(screen_frame.REQUEST)

    async def next_screen(self, seconds: float = 5) -> ScreenFrame:
        waiter = asyncio.get_running_loop().create_future()
        self.screen_waiters.append(waiter)
        try:
            async with self.timeout(seconds):
                return await waiter
        finally:
            if waiter in self.screen_waiters:
                self.screen_waiters.remove(waiter)

    def type(self, text: str) -> None:
        self.send(text.encode())

    def close(self) -> None:
        self.log.close()

    async def wait_for(self, text: str, seconds: float = 10) -> str:
        waiter = (text, asyncio.get_running_loop().create_future())
        self.waiters.append(waiter)
        try:
            async with self.timeout(seconds):
                return await waiter[1]
        finally:
            if waiter in self.waiters:
                self.waiters.remove(waiter)

    def state(self) -> int | None:
        states = [line for line in self.lines if line.startswith("slate.state: ")]
        return int(states[-1].split(": ")[1]) if states else None


async def open_board(port: str, log: Path) -> tuple[Link, asyncio.Task]:
    reader, writer = await serial_asyncio_fast.open_serial_connection(
        url=port, baudrate=BAUD
    )
    link = Link(writer.write, log)

    async def read() -> None:
        try:
            while chunk := await reader.read(65536):
                link.feed(chunk)
        finally:
            writer.close()
            link.close()

    task = asyncio.create_task(read())
    booted = asyncio.create_task(link.wait_for("slate.state: 0"))
    try:
        board = writer.transport.serial
        board.dtr = False
        await asyncio.sleep(0.1)
        board.rts = True
        await asyncio.sleep(0.15)
        board.rts = False
        await booted
    except BaseException:
        task.cancel()
        booted.cancel()
        await asyncio.gather(task, booted, return_exceptions=True)
        raise
    return link, task
