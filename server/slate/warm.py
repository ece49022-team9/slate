import argparse
import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import aclosing
from typing import Any

import httpx

from slate.board import ROOT
from slate.stack import SETTINGS
from slate.tasks.store import Store
from slate.voice.device import simulate

logger = logging.getLogger("slate.warm")
FLAG = "warm/flag"
PING_SECONDS = 20.0
GEMINI_SECONDS = 300.0
HERMES_SECONDS = 240.0
APPLY_SECONDS = 600.0
WARM_SCALEDOWN_SECONDS = 1200
DEFAULT_HOURS = 12.0
LONGEST_HOURS = 48.0
AUTOSCALER_FIELDS = (
    "min_containers",
    "max_containers",
    "buffer_containers",
    "scaledown_window",
)
HERMES_PROMPT = (
    "This is a warm-up check, not a request. Reply with only OK. Do not use tools "
    "or save memories."
)


class Backend:
    def __init__(self, name: str, service: Any) -> None:
        self.name = name
        self.service = service

    async def ping(self) -> None:
        await self.service.warm.remote.aio()

    async def autoscaler(self, **changes: Any) -> dict:
        settings = await self.service.update_autoscaler.aio(**changes)
        return {name: getattr(settings, name, None) for name in AUTOSCALER_FIELDS}


Speak = Callable[[str], AsyncIterator[bytes]]


class Keeper:
    def __init__(
        self,
        store: Store,
        backends: Callable[[], list[Backend]],
        agent_factory: Callable[[], Any],
        speak: Speak,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.store = store
        self.backends = backends
        self.agent_factory = agent_factory
        self.speak = speak
        self.clock = clock
        self.state: dict | None = None
        self.loop: asyncio.Task | None = None
        self.agent: Any = None
        self.lock = asyncio.Lock()
        self.last: dict[str, float] = {}

    @property
    def on(self) -> bool:
        return self.state is not None and self.state["until"] > self.clock()

    async def start(self) -> None:
        saved = await self.store.get(FLAG)
        if not saved or not saved.get("on"):
            return
        if saved["until"] <= self.clock():
            logger.info("slate.warm: warm mode ended while the service was down")
            await self.restore(saved)
            return
        logger.info("slate.warm: warm mode stays on until %.0f", saved["until"])
        self.state = saved
        await self.apply()
        self.begin()

    async def close(self) -> None:
        loop, self.loop = self.loop, None
        if loop is not None and loop is not asyncio.current_task():
            loop.cancel()
            await asyncio.gather(loop, return_exceptions=True)
        if self.agent is not None:
            await self.agent.close()
            self.agent = None

    async def turn_on(self, hours: float) -> dict:
        hours = max(0.1, min(hours, LONGEST_HOURS))
        async with self.lock:
            if self.state is None:
                before = {}
                for backend in self.backends():
                    before[backend.name] = await backend.autoscaler()
                self.state = {"on": True, "before": before}
            self.state["since"] = self.state.get("since") or self.clock()
            self.state["until"] = self.clock() + hours * 3600
            await self.store.put(FLAG, self.state)
            await self.apply()
            self.begin()
        logger.info("slate.warm: warm mode on for %.1f h", hours)
        return self.status()

    async def turn_off(self) -> dict:
        async with self.lock:
            saved = self.state or await self.store.get(FLAG)
            self.state = None
            await self.close()
            if saved:
                await self.restore(saved)
        logger.info("slate.warm: warm mode off")
        return self.status()

    async def apply(self) -> None:
        for backend in self.backends():
            await backend.autoscaler(
                min_containers=1, scaledown_window=WARM_SCALEDOWN_SECONDS
            )
            logger.info("slate.warm: %s held warm", backend.name)

    async def restore(self, saved: dict) -> None:
        before = saved.get("before") or {}
        for backend in self.backends():
            settings = before.get(backend.name)
            if not settings:
                logger.error("slate.warm: no saved autoscaler for %s", backend.name)
                continue
            await backend.autoscaler(
                min_containers=settings.get("min_containers") or 0,
                scaledown_window=settings.get("scaledown_window"),
            )
            logger.info("slate.warm: %s back to %s", backend.name, settings)
        await self.store.put(FLAG, {"on": False, "ended": self.clock()})

    def begin(self) -> None:
        if self.loop is None or self.loop.done():
            self.loop = asyncio.create_task(self.keep())

    async def keep(self) -> None:
        while True:
            if not self.on:
                logger.info("slate.warm: warm mode reached its end time")
                await self.turn_off()
                return
            await self.tick()
            await asyncio.sleep(PING_SECONDS)

    async def tick(self) -> None:
        now = self.clock()
        if now - self.last.get("autoscaler", float("-inf")) >= APPLY_SECONDS:
            if await self.attempt("autoscaler", self.apply):
                self.last["autoscaler"] = now
        for backend in self.backends():
            await self.attempt(backend.name, backend.ping)
        if now - self.last.get("gemini", float("-inf")) >= GEMINI_SECONDS:
            if await self.attempt("speech", self.prime_speech):
                self.last["gemini"] = now
        if now - self.last.get("hermes", float("-inf")) >= HERMES_SECONDS:
            if await self.attempt("hermes", self.prime_agent):
                self.last["hermes"] = now

    async def attempt(self, name: str, work: Callable[[], Awaitable[None]]) -> bool:
        try:
            await work()
            return True
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("slate.warm: keeping %s warm failed", name, exc_info=True)
            return False

    async def prime_speech(self) -> None:
        async with aclosing(self.speak("OK.")) as stream:
            async for _ in stream:
                pass

    async def prime_agent(self) -> None:
        if self.agent is None:
            self.agent = self.agent_factory()
        async with asyncio.timeout(120):
            await self.agent.run(HERMES_PROMPT)

    def status(self) -> dict:
        if not self.on:
            return {"on": False}
        return {
            "on": True,
            "since": self.state["since"],
            "until": self.state["until"],
            "held": sorted(self.state.get("before", {})),
            "last": dict(self.last),
        }


def cloud() -> tuple[str, str]:
    settings = json.loads(SETTINGS.read_text())
    return settings["url"].rstrip("/"), settings["device_token"]


async def switch(on: bool, hours: float, probe: bool) -> None:
    url, token = cloud()
    async with httpx.AsyncClient(timeout=120) as client:
        response = await client.post(
            url + "/api/warm",
            json={"on": on, "hours": hours},
            headers={"Authorization": f"Bearer {token}"},
        )
        response.raise_for_status()
        print(json.dumps(response.json(), indent=1))
    if on and probe:
        started = time.monotonic()
        result = await simulate(
            ROOT / ".local/agent-runs/spoken-input.wav", profile=True
        )
        device = result.timings["device"]["marks_ns"]
        first = device.get("reply_first_audible")
        end = device.get("end_requested")
        print(
            json.dumps(
                {
                    "probe_reply": result.reply,
                    "end_to_first_audio_ms": round((first - end) / 1e6)
                    if first and end
                    else None,
                    "probe_seconds": round(time.monotonic() - started, 1),
                }
            )
        )


async def status() -> None:
    url, token = cloud()
    async with httpx.AsyncClient(timeout=30) as client:
        response = await client.get(
            url + "/api/warm", headers={"Authorization": f"Bearer {token}"}
        )
        response.raise_for_status()
        print(json.dumps(response.json(), indent=1))


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["on", "off", "status"])
    parser.add_argument("--hours", type=float, default=DEFAULT_HOURS)
    parser.add_argument("--no-probe", action="store_true")
    args = parser.parse_args()
    if args.command == "status":
        asyncio.run(status())
    else:
        asyncio.run(switch(args.command == "on", args.hours, not args.no_probe))


if __name__ == "__main__":
    main()
