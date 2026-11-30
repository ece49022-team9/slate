import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np
from slate.browser import board as board_module
from slate.browser.board import BoardBridge
from slate.link import Link
from slate.screen_frame import encode


def fake_board(directory: str, answer: bool):
    sent: list[bytes] = []
    counter = {"frame": 0}
    holder: dict[str, Link] = {}

    def send(data: bytes) -> None:
        sent.append(data)
        if data == b"v" and answer:
            counter["frame"] += 1
            pixels = np.full((240, 320), counter["frame"], np.uint16)
            stream = b"slate.state: 1\r\n" + encode(pixels, frame=counter["frame"])
            loop = asyncio.get_running_loop()
            for at in range(0, len(stream), 7):
                loop.call_soon(holder["link"].feed, stream[at : at + 7])

    link = Link(send, Path(directory) / "serial.log")
    holder["link"] = link
    return link, sent


class BoardScreenTests(unittest.IsolatedAsyncioTestCase):
    async def test_mirror_follows_the_board_and_keeps_line_parsing(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            mock.patch.object(board_module, "SCREEN_SECONDS", 0.01),
        ):
            link, sent = fake_board(directory, answer=True)
            bridge = BoardBridge(log=Path(directory) / "demo.log")
            bridge.attach(link, "/dev/fake")
            task = asyncio.create_task(bridge.watch_screen())
            try:
                async with asyncio.timeout(5):
                    while bridge.screen is None or bridge.screen.frame < 3:
                        await asyncio.sleep(0.01)
            finally:
                task.cancel()
                link.close()
            snapshot = bridge.snapshot()["screen"]
            self.assertGreaterEqual(snapshot["frame"], 3)
            self.assertEqual((snapshot["width"], snapshot["height"]), (320, 240))
            self.assertEqual(bridge.state, "listening")
            self.assertEqual(bridge.screen_image(), bridge.screen.png())
            self.assertTrue(bridge.screen_image().startswith(b"\x89PNG"))
            self.assertEqual(link.screen_errors, [])
            self.assertGreaterEqual(sent.count(b"v"), 3)

    async def test_no_requests_without_a_viewer_and_back_off_without_a_tft(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            mock.patch.object(board_module, "SCREEN_SECONDS", 0.01),
            mock.patch.object(board_module, "SCREEN_WAIT_SECONDS", 0.02),
            mock.patch.object(board_module, "SCREEN_IDLE_SECONDS", 10),
        ):
            link, sent = fake_board(directory, answer=False)
            bridge = BoardBridge(log=Path(directory) / "demo.log")
            bridge.screen_wanted = lambda: False
            bridge.attach(link, "/dev/fake")
            task = asyncio.create_task(bridge.watch_screen())
            await asyncio.sleep(0.2)
            self.assertEqual(sent.count(b"v"), 0)
            bridge.screen_wanted = lambda: True
            await asyncio.sleep(0.5)
            task.cancel()
            link.close()
            self.assertEqual(sent.count(b"v"), board_module.SCREEN_TRIES)
            self.assertIsNone(bridge.snapshot()["screen"])
            self.assertIsNone(bridge.screen_image())


if __name__ == "__main__":
    unittest.main()
