import argparse
import asyncio
import json
import os
import subprocess
import time

from slate.stack import APP
from slate.voice.device import LinkSilent, ProtocolDevice, cloud

LIVE_APPS = {"slate"}
FREEZE = (
    "import os, signal\n"
    "for pid in filter(str.isdigit, os.listdir('/proc')):\n"
    "    line = open(f'/proc/{pid}/cmdline', 'rb').read()\n"
    "    if int(pid) != os.getpid() and b'uvicorn' in line and b'slate.app' in line:\n"
    "        os.kill(int(pid), signal.SIGSTOP)\n"
    "        print('stopped', pid)\n"
)


def run_modal(*arguments: str) -> str:
    return subprocess.run(
        ["modal", *arguments], check=True, capture_output=True, text=True
    ).stdout


async def modal(*arguments: str) -> str:
    return await asyncio.to_thread(run_modal, *arguments)


async def containers() -> list[str]:
    return [
        entry["container_id"]
        for entry in json.loads(await modal("container", "list", "--json"))
        if entry["app_name"] == APP
    ]


def say(started: float, text: str) -> None:
    print(f"[{time.monotonic() - started:7.2f} s] {text}", flush=True)


async def connected(url: str, token: str, started: float, limit: float):
    deadline = time.monotonic() + limit
    attempt = 0
    while time.monotonic() < deadline:
        attempt += 1
        device = ProtocolDevice(
            url, token, log=lambda note: say(started, f"device {note['kind']} {note}")
        )
        try:
            async with asyncio.timeout(20):
                await device.connect()
                await device.wait(lambda device=device: device.silence.armed, 15)
            return device, attempt
        except Exception as error:
            say(started, f"reconnect attempt {attempt} failed: {error!r}")
            await device.drop()
            await asyncio.sleep(2)
    raise TimeoutError("slate.link_probe: no replacement answered")


async def probe(mode: str, url: str, token: str) -> dict:
    started = time.monotonic()
    device, _ = await connected(url, token, started, 60)
    try:
        (container,) = await containers()
        say(started, f"connected to container {container}; keepalives arriving")
        await asyncio.sleep(12)
        if device.link_lost() is not None or device.receiver.done():
            raise RuntimeError("slate.link_probe: the link died before the cut")
        say(started, "still connected after 12 s")
        cut_at = time.monotonic()
        try:
            if mode == "freeze":
                await modal(
                    "container", "exec", container, "--", "python", "-c", FREEZE
                )
                say(started, "froze uvicorn with SIGSTOP inside the container")
            else:
                await modal("container", "stop", "-y", container)
                say(started, "modal container stop returned")
            try:
                await device.wait(lambda: device.receiver.done(), 120)
                outcome = "silent" if device.lost else "closed"
            except LinkSilent as error:
                outcome = "silent"
                say(started, str(error))
            except TimeoutError:
                outcome = "hung"
            noticed_at = time.monotonic()
            last_frame = device.silence.heard_at
            say(started, f"client saw the link end: {outcome}")
        finally:
            if mode == "freeze":
                await modal("container", "stop", "-y", container)
                say(started, "stopped the frozen container")
        replacement, attempts = await connected(url, token, started, 300)
        back_at = time.monotonic()
        after = await containers()
        say(started, f"reconnected after {attempts} attempts; containers now {after}")
        await replacement.close()
        return {
            "mode": mode,
            "outcome": outcome,
            "last_frame_to_notice_s": round(noticed_at - last_frame, 2),
            "cut_started_to_notice_s": round(noticed_at - cut_at, 2),
            "cut_started_to_reconnect_s": round(back_at - cut_at, 2),
            "old_container": container,
            "new_containers": after,
        }
    finally:
        await device.drop()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("stop", "freeze"))
    args = parser.parse_args()
    if APP in LIVE_APPS or not os.getenv("SLATE_APP"):
        raise SystemExit("slate.link_probe: pass SLATE_APP=<experiment app>")
    url, token = cloud()
    print(json.dumps(asyncio.run(probe(args.mode, url, token)), indent=2))


if __name__ == "__main__":
    main()
