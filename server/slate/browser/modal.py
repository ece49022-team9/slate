import argparse
import asyncio
import json
import logging
import os
import secrets
import signal
from contextlib import suppress
from pathlib import Path
from urllib.parse import urlparse

import httpx
import modal
from modal.exception import NotFoundError, SandboxTerminatedError

from slate.agent.runtime import BROWSER as STATE
from slate.agent.runtime import point_browser
from slate.stack import APP

logger = logging.getLogger("slate.browser")
TAGS = {"slate": "browser"}
HERE = Path(__file__).parent
IMAGE = (
    modal.Image.debian_slim(python_version="3.12")
    .add_local_file(HERE / "machine.sh", "/opt/browser/machine.sh", copy=True)
    .add_local_dir(HERE / "voxl", "/opt/browser/voxl", copy=True)
    .run_commands("bash /opt/browser/machine.sh")
    .uv_pip_install("aiohttp==3.13.3")
    .add_local_python_source("slate")
)


async def describe(sandbox: modal.Sandbox) -> dict:
    process = await sandbox.exec.aio(
        "python",
        "-c",
        "import urllib.request; "
        "print(urllib.request.urlopen('http://127.0.0.1:9222/json/version')"
        ".read().decode())",
    )
    version = json.loads(await process.stdout.read.aio())
    code = await sandbox.exec.aio("printenv", "SLATE_BROWSER_TEST_CODE")
    credentials = await sandbox.create_connect_token.aio(port=9222)
    fixture_credentials = await sandbox.create_connect_token.aio(port=8080)
    path = urlparse(version["webSocketDebuggerUrl"]).path
    cdp = credentials.url.replace("https://", "wss://").rstrip("/") + path
    cdp += "?_modal_connect_token=" + credentials.token
    async with httpx.AsyncClient() as client:
        response = await client.get(credentials.url + "/json/version")
        if response.status_code not in (401, 403):
            raise RuntimeError("Modal allowed unauthenticated access to Chromium")
        response = await client.get(
            credentials.url + "/json/version",
            headers={"Authorization": "Bearer " + credentials.token},
        )
        response.raise_for_status()
        if "webSocketDebuggerUrl" not in response.json():
            raise RuntimeError("Authenticated Modal endpoint did not expose CDP")
    return {
        "sandbox_id": sandbox.object_id,
        "cdp_url": cdp,
        "test_code": (await code.stdout.read.aio()).strip(),
        "fixture_url": fixture_credentials.url.rstrip("/")
        + "/fixture"
        + "?_modal_connect_token="
        + fixture_credentials.token,
    }


async def live() -> dict:
    app = await modal.App.lookup.aio(f"{APP}-browser")
    async for sandbox in modal.Sandbox.list.aio(app_id=app.app_id, tags=TAGS):
        if await sandbox.poll.aio() is None:
            return await describe(sandbox)
    raise RuntimeError("slate.browser: no running Modal Chromium; is make cloud up?")


async def start() -> None:
    os.umask(0o077)
    if STATE.exists():
        raise RuntimeError("Browser state already exists; run make browser-stop first")
    app = await modal.App.lookup.aio(f"{APP}-browser", create_if_missing=True)
    sandbox = await modal.Sandbox.create.aio(
        "python",
        "-m",
        "slate.browser.chromium",
        app=app,
        tags=TAGS,
        image=IMAGE,
        workdir="/root",
        cpu=4.0,
        memory=4096,
        timeout=4 * 3600,
        experimental_options={"vm_runtime": True},
        readiness_probe=modal.Probe.with_exec("test", "-f", "/tmp/browser-ready"),
        env={"SLATE_BROWSER_TEST_CODE": secrets.token_hex(8)},
    )
    try:
        await sandbox.wait_until_ready.aio(timeout=120)
        STATE.parent.mkdir(parents=True, exist_ok=True)
        STATE.write_text(json.dumps(await describe(sandbox)))
        point_browser()
        print(
            f"slate.browser: authenticated Modal Chromium ready ({sandbox.object_id}); "
            "run make browser-stop when done"
        )
    except BaseException:
        await sandbox.terminate.aio()
        raise


async def stop() -> None:
    if STATE.exists():
        try:
            sandbox = await modal.Sandbox.from_id.aio(
                json.loads(STATE.read_text())["sandbox_id"]
            )
            await sandbox.terminate.aio()
        except (NotFoundError, SandboxTerminatedError):
            print("slate.browser: sandbox already stopped; clearing local state")
        STATE.unlink()
        point_browser()
        print("slate.browser: Modal Chromium stopped")


async def ensure() -> None:
    if not STATE.exists():
        return
    try:
        sandbox = await modal.Sandbox.from_id.aio(
            json.loads(STATE.read_text())["sandbox_id"]
        )
        if await sandbox.poll.aio() is None:
            return
    except NotFoundError:
        pass
    logger.warning("slate.browser: Modal Chromium stopped; starting a new one")
    STATE.unlink()
    await start()


async def run() -> None:
    logging.basicConfig(level=logging.INFO)
    stopping = asyncio.Event()
    loop = asyncio.get_running_loop()
    for number in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(number, stopping.set)
    try:
        while not stopping.is_set():
            try:
                if STATE.exists():
                    await ensure()
                else:
                    await start()
            except Exception:
                logger.exception("slate.browser: could not start Modal Chromium")
            with suppress(TimeoutError):
                await asyncio.wait_for(stopping.wait(), 60)
    finally:
        await stop()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["run", "start", "stop"])
    args = parser.parse_args()
    commands = {"run": run, "start": start, "stop": stop}
    asyncio.run(commands[args.command]())


if __name__ == "__main__":
    main()
