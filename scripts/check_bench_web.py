import argparse
import asyncio
import base64
import functools
import http.server
import json
import socket
import threading
import time
from pathlib import Path

import numpy as np
from playwright.async_api import async_playwright
from slate.bench_bridge import BenchBridge, fixture_line
from slate.breadboard import breadboard
from slate.screen.fixtures import SCENES
from slate.screen_frame import encode
from slate.st7789 import rgb888

ROOT = Path(__file__).resolve().parents[1]
WEB_DIST = ROOT / "web/dist"
FAKE_SERIAL_JS = Path(__file__).resolve().with_name("fake_serial_bench.js")


def make_orb_frame(color565: int, accent565: int, frame_no: int) -> str:
    y, x = np.mgrid[0:320, 0:240]
    pixels = np.full((320, 240), 0x0841, np.uint16)
    dist2 = (x - 120) ** 2 + (y - 132) ** 2
    pixels = np.where(dist2 < 46**2, color565, pixels)
    pixels = np.where(dist2 < 24**2, accent565, pixels)
    pixels[14:22, 18:72] = 0xBDF7
    pixels[242:252, 48:192] = accent565
    pixels[264:270, 68:172] = 0x9CD3
    return base64.b64encode(encode(pixels, frame=frame_no)).decode("ascii")


def make_card_frame(header565: int, card565: int, stripe565: int, frame_no: int) -> str:
    pixels = np.full((320, 240), 0x0841, np.uint16)
    y, x = np.mgrid[0:320, 0:240]
    orb = (x - 36) ** 2 + (y - 54) ** 2 < 16**2
    pixels = np.where(orb, header565, pixels)
    pixels[48:60, 64:188] = 0xFFFF
    pixels[92:286, 12:228] = card565
    pixels[106:116, 26:160] = stripe565
    pixels[132:182, 26:118] = header565
    pixels[198:208, 26:208] = 0xDEDB
    pixels[220:228, 26:182] = 0x9CD3
    return base64.b64encode(encode(pixels, frame=frame_no)).decode("ascii")


def start_static_server(
    directory: Path,
) -> tuple[http.server.ThreadingHTTPServer, int]:
    class QuietHandler(http.server.SimpleHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:
            return

    handler = functools.partial(QuietHandler, directory=str(directory))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, port


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


async def launch_browser(playwright):
    try:
        return await playwright.chromium.launch(headless=True)
    except Exception:
        return await playwright.chromium.launch(channel="chrome", headless=True)


async def run_fake_serial_e2e(base_url: str, out: Path) -> None:
    frames = {
        "idle": make_orb_frame(0x1D53, 0x36B3, 1),
        "weather": make_card_frame(0xFD20, 0x18E4, 0xFFE0, 2),
        "interrupted": make_card_frame(0xF800, 0x2082, 0xFA08, 3),
        "approval": make_card_frame(0xFEA0, 0x2103, 0xFFE0, 4),
        "muted": make_orb_frame(0x4208, 0x6B4D, 5),
        "replay": make_card_frame(0x1E69, 0x10C3, 0x36B3, 6),
    }
    init_js = (
        f"window.__BENCH_FAKE_FRAMES__ = {json.dumps(frames)};\n"
        + FAKE_SERIAL_JS.read_text()
    )
    async with async_playwright() as playwright:
        browser = await launch_browser(playwright)
        context = await browser.new_context(viewport={"width": 1280, "height": 900})
        page = await context.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        await page.add_init_script(init_js)

        await page.goto(f"{base_url}/#/dev", wait_until="networkidle")
        await page.locator("h1", has_text="Developer tools").wait_for()
        await page.screenshot(path=str(out / "01-dev-hub.png"))

        await page.locator("a", has_text="Judge bench").click()
        await page.locator("h1", has_text="Judge bench").wait_for()

        await page.get_by_test_id("connect-usb").click()
        banner = page.get_by_test_id("connection-banner")
        await banner.wait_for()
        banner_text = await banner.inner_text()
        assert "Port is busy" in banner_text, banner_text
        await page.screenshot(path=str(out / "02-bench-busy-port.png"))

        await page.get_by_test_id("connect-usb").click()
        await page.get_by_test_id("disconnect").wait_for()
        await page.wait_for_function(
            """() => {
              const c = document.querySelector('[data-testid="screen-canvas"]');
              if (!c || c.style.display === 'none') return false;
              const d = c.getContext('2d').getImageData(120, 132, 1, 1).data;
              return d[0] + d[1] + d[2] > 0;
            }""",
            timeout=5000,
        )

        await page.get_by_test_id("run-mute-mic").click()
        await page.wait_for_selector(
            '[data-testid="check-mute-mic"][data-status="pass"]', timeout=8000
        )

        await page.get_by_test_id("run-pcb-bringup").click()
        await page.wait_for_selector(
            '[data-testid="check-pcb-bringup"][data-status="pass"]', timeout=8000
        )

        await page.evaluate("window.__benchFake.setScenario('weather')")
        await page.get_by_test_id("run-voice-weather").click()
        await page.get_by_test_id("prompt-send").click()
        await page.wait_for_selector(
            '[data-testid="check-voice-weather"][data-status="pass"]', timeout=8000
        )

        await page.evaluate("window.__benchFake.setScenario('wifi-cut')")
        await page.get_by_test_id("run-wifi-cut").click()
        await page.get_by_test_id("prompt-send").click()
        await page.wait_for_selector(
            '[data-testid="check-wifi-cut"][data-status="pass"]', timeout=8000
        )

        await page.evaluate("window.__benchFake.setScenario('approval')")
        await page.get_by_test_id("run-approval").click()
        await page.get_by_test_id("prompt-send").click()
        await page.get_by_test_id("prompt-approve").click()
        await page.wait_for_selector(
            '[data-testid="check-approval"][data-status="pass"]', timeout=10000
        )

        await page.evaluate("window.__benchFake.setScenario('replay')")
        await page.get_by_test_id("run-background-replay").click()
        await page.get_by_test_id("prompt-send").click()
        await page.wait_for_selector(
            '[data-testid="check-background-replay"][data-status="pass"]',
            timeout=10000,
        )

        tally = await page.locator("text=6 / 6 passed").inner_text()
        assert "6 / 6 passed" in tally.lower(), tally
        await page.screenshot(
            path=str(out / "03-bench-all-checks-pass.png"), full_page=True
        )

        await page.evaluate("window.__benchFake.unplug(); window.scrollTo(0, 0)")
        await page.get_by_test_id("connection-banner").wait_for()
        reconn_text = await page.get_by_test_id("connection-banner").inner_text()
        assert "Waiting for USB replug" in reconn_text, reconn_text
        await page.screenshot(path=str(out / "04-bench-unplug-reconnecting.png"))

        await page.evaluate("window.__benchFake.replug()")
        await page.wait_for_function(
            """() => {
              const b = document.querySelector('[data-testid="connection-banner"]');
              return !b && document.body.innerText.toLowerCase().includes('connected');
            }""",
            timeout=5000,
        )

        assert not errors, f"Page errors during fake serial E2E: {errors}"
        await browser.close()
    print("bench.e2e.fake: PASS (6/6 checks, busy-port recovery, USB unplug/replug)")


async def run_qemu_bridge_e2e(base_url: str, out: Path) -> None:
    from websockets.asyncio.server import serve

    ws_port = free_port()
    async with breadboard(
        realtime=True,
        connect_cloud=False,
        provision_cloud=False,
        panel="tft",
        environment="sim-tft",
    ) as bench:
        bridge = BenchBridge(bench)
        mic_task = asyncio.create_task(bridge.pump_mic())
        try:
            async with serve(bridge.serve, "127.0.0.1", ws_port, compression=None):
                async with async_playwright() as playwright:
                    browser = await launch_browser(playwright)
                    context = await browser.new_context(
                        viewport={"width": 1280, "height": 900}
                    )
                    page = await context.new_page()
                    errors: list[str] = []
                    page.on("pageerror", lambda err: errors.append(str(err)))

                    url = f"{base_url}/#/dev/bench?bridge=ws://127.0.0.1:{ws_port}"
                    await page.goto(url, wait_until="networkidle")
                    await page.get_by_test_id("disconnect").wait_for(timeout=15000)
                    await page.wait_for_function(
                        """() => {
                          const m = document.querySelector(
                            '[data-testid="screen-meta"]'
                          );
                          return m && m.innerText.includes('240x320');
                        }""",
                        timeout=15000,
                    )
                    await asyncio.sleep(0.5)
                    await page.screenshot(path=str(out / "05-bench-qemu-live-orb.png"))

                    weather_scene = next(
                        (name for name in SCENES if "weather" in name),
                        next(iter(SCENES)),
                    )
                    bench.uart.extend(fixture_line(weather_scene).encode())
                    await bench.link.wait_for(
                        f"slate.display.fixture: {weather_scene}", 10
                    )
                    await asyncio.sleep(0.8)
                    await page.get_by_test_id("refresh-frame").click()
                    await asyncio.sleep(0.6)

                    canvas_rgba = await page.evaluate(
                        """() => {
                          const c = document.querySelector(
                            '[data-testid="screen-canvas"]'
                          );
                          const ctx = c.getContext('2d');
                          return Array.from(
                            ctx.getImageData(0, 0, c.width, c.height).data
                          );
                        }"""
                    )
                    got_rgb = np.array(canvas_rgba, dtype=np.uint8).reshape(
                        320, 240, 4
                    )[:, :, :3]
                    matched = any(
                        np.array_equal(got_rgb, rgb888(snap.view))
                        for snap in list(bench.panel.frames)[-60:]
                    )
                    assert matched, (
                        "Browser canvas did not match any recent QEMU ST7789 "
                        "panel snapshot pixel for pixel"
                    )
                    await page.screenshot(path=str(out / "06-bench-qemu-weather.png"))

                    await page.get_by_test_id("run-mute-mic").click()
                    await page.wait_for_selector(
                        '[data-testid="check-mute-mic"][data-status="pass"]',
                        timeout=15000,
                    )

                    await page.get_by_test_id("run-pcb-bringup").click()
                    await page.wait_for_function(
                        """() => {
                          const el = document.querySelector(
                            '[data-testid="check-pcb-bringup"]'
                          );
                          const st = el && el.getAttribute('data-status');
                          return st === 'pass' || st === 'fail';
                        }""",
                        timeout=15000,
                    )
                    pcb_el = page.get_by_test_id("check-pcb-bringup")
                    pcb_status = await pcb_el.get_attribute("data-status")
                    pcb_text = await pcb_el.inner_text()
                    assert "240x320" in pcb_text, pcb_text
                    assert "Serial & status receipt" in pcb_text, pcb_text
                    await page.screenshot(
                        path=str(out / "07-bench-qemu-checks.png"), full_page=True
                    )

                    assert not errors, f"Page errors during QEMU E2E: {errors}"
                    await browser.close()
                    print(
                        "bench.e2e.qemu: PASS "
                        f"(240x320 exact pixel match on {weather_scene}, "
                        f"mute-mic=pass, pcb-bringup={pcb_status})"
                    )
        finally:
            mic_task.cancel()
            await asyncio.gather(mic_task, return_exceptions=True)


async def run_all(mode: str, out: Path) -> None:
    if not WEB_DIST.is_dir():
        raise SystemExit("web/dist is missing; run npm --prefix web run build first")
    out.mkdir(parents=True, exist_ok=True)
    server, http_port = start_static_server(WEB_DIST)
    base_url = f"http://127.0.0.1:{http_port}"
    started = time.monotonic()
    try:
        if mode in ("fake", "all"):
            await run_fake_serial_e2e(base_url, out)
        if mode in ("qemu", "all"):
            await run_qemu_bridge_e2e(base_url, out)
    finally:
        server.shutdown()
        server.server_close()
    elapsed = time.monotonic() - started
    print(f"bench.e2e: done in {elapsed:.1f} s; screenshots in {out}")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Run Playwright E2E checks for the browser judge bench"
    )
    parser.add_argument("--mode", choices=("fake", "qemu", "all"), default="all")
    parser.add_argument("--out", type=Path, default=ROOT / ".local/bench-e2e")
    args = parser.parse_args()
    asyncio.run(run_all(args.mode, args.out))


if __name__ == "__main__":
    main()
