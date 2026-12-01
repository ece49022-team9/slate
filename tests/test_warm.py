import asyncio
import os
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from slate.app import app
from slate.tasks.store import MemoryStore
from slate.warm import FLAG, WARM_SCALEDOWN_SECONDS, Keeper

TOKEN = "device-token-for-tests"


class Clock:
    def __init__(self) -> None:
        self.now = 1_800_000_000.0

    def __call__(self) -> float:
        return self.now


class FakeBackend:
    def __init__(self, name: str, settings: dict) -> None:
        self.name = name
        self.settings = dict(settings)
        self.pings = 0
        self.changes: list[dict] = []

    async def ping(self) -> None:
        self.pings += 1

    async def autoscaler(self, **changes) -> dict:
        self.changes.append(changes)
        for key, value in changes.items():
            if value is not None:
                self.settings[key] = value
        return dict(self.settings)


class FakeAgent:
    def __init__(self) -> None:
        self.runs = 0
        self.closed = False

    async def run(self, message, progress=None, **_):
        self.runs += 1
        return "OK"

    async def close(self):
        self.closed = True


STATIC = {
    "min_containers": 0,
    "max_containers": 1,
    "buffer_containers": 0,
    "scaledown_window": 60,
}


def keeper(store=None, clock=None, backends=None):
    backends = backends if backends is not None else [FakeBackend("slate-stt", STATIC)]
    agents: list[FakeAgent] = []
    spoken: list[str] = []

    def agent():
        agents.append(FakeAgent())
        return agents[-1]

    async def speak(text):
        spoken.append(text)
        yield b"\x00\x00"

    made = Keeper(
        store or MemoryStore(),
        lambda: backends,
        agent,
        speak,
        clock=clock or Clock(),
    )
    return made, backends, agents, spoken


class KeeperTests(unittest.IsolatedAsyncioTestCase):
    async def test_off_by_default_touches_nothing(self):
        calls = []
        store = MemoryStore()
        made = Keeper(
            store,
            lambda: calls.append("backends") or [],
            lambda: calls.append("agent"),
            lambda text: calls.append("speak"),
        )
        await made.start()
        self.assertEqual(calls, [])
        self.assertIsNone(made.loop)
        self.assertEqual(made.status(), {"on": False})
        self.assertEqual(store.data, {})

    async def test_on_holds_backends_warm_and_primes_speech_and_agent(self):
        made, backends, agents, spoken = keeper()
        with patch("slate.warm.PING_SECONDS", 0.01):
            status = await made.turn_on(3)
            for _ in range(100):
                await asyncio.sleep(0.01)
                if backends[0].pings >= 3:
                    break
        self.assertTrue(status["on"])
        self.assertEqual(backends[0].settings["min_containers"], 1)
        self.assertEqual(
            backends[0].settings["scaledown_window"], WARM_SCALEDOWN_SECONDS
        )
        self.assertGreaterEqual(backends[0].pings, 3)
        self.assertEqual(spoken[:1], ["OK."])
        self.assertEqual(agents[0].runs, 1)
        saved = await made.store.get(FLAG)
        self.assertEqual(saved["before"]["slate-stt"], STATIC)
        await made.turn_off()
        self.assertEqual(backends[0].settings, STATIC)
        self.assertEqual(made.status(), {"on": False})
        self.assertIsNone(made.loop)
        self.assertTrue(agents[0].closed)
        self.assertFalse((await made.store.get(FLAG))["on"])

    async def test_turning_on_twice_keeps_the_original_settings_to_restore(self):
        made, backends, _, _ = keeper()
        await made.turn_on(1)
        await made.turn_on(2)
        await made.turn_off()
        self.assertEqual(backends[0].settings, STATIC)

    async def test_a_restarted_service_resumes_warm_mode_until_its_end(self):
        store, clock = MemoryStore(), Clock()
        first, backends, _, _ = keeper(store, clock)
        await first.turn_on(2)
        await first.close()
        backends[0].settings = dict(STATIC)
        second, _, _, _ = keeper(store, clock, backends)
        await second.start()
        self.assertTrue(second.on)
        self.assertEqual(backends[0].settings["min_containers"], 1)
        await second.close()
        clock.now += 3 * 3600
        third, _, _, _ = keeper(store, clock, backends)
        await third.start()
        self.assertFalse(third.on)
        self.assertEqual(backends[0].settings, STATIC)

    async def test_warm_mode_turns_itself_off_at_its_end_time(self):
        clock = Clock()
        made, backends, _, _ = keeper(clock=clock)
        with patch("slate.warm.PING_SECONDS", 0.01):
            await made.turn_on(1)
            clock.now += 3601
            for _ in range(100):
                await asyncio.sleep(0.01)
                if not made.on and made.loop is None:
                    break
        self.assertEqual(backends[0].settings, STATIC)
        self.assertEqual(made.status(), {"on": False})

    async def test_a_redeploy_that_resets_the_autoscaler_is_reheld(self):
        clock = Clock()
        made, backends, _, _ = keeper(clock=clock)
        await made.turn_on(4)
        backends[0].settings = dict(STATIC)
        clock.now += 601
        await made.tick()
        self.assertEqual(backends[0].settings["min_containers"], 1)
        await made.turn_off()

    async def test_failures_while_warm_are_logged_not_raised(self):
        made, backends, _, _ = keeper()

        async def broken():
            raise RuntimeError("gpu queue full")

        backends[0].ping = broken
        await made.turn_on(1)
        with self.assertLogs("slate.warm", "WARNING"):
            await made.tick()
        await made.turn_off()


class WarmRouteTests(unittest.TestCase):
    def test_routes_need_the_device_token_and_switch_the_keeper(self):
        backends = [FakeBackend("slate-stt", STATIC)]
        with (
            patch.dict(os.environ, {"SLATE_DEVICE_TOKEN": TOKEN}),
            patch(
                "slate.app.speech_backends",
                return_value={},
            ),
            TestClient(app) as client,
        ):
            app.state.warm.backends = lambda: backends
            app.state.warm.agent_factory = FakeAgent

            async def speak(text):
                yield b"\x00\x00"

            app.state.warm.speak = speak
            self.assertEqual(client.get("/api/warm").status_code, 401)
            self.assertEqual(
                client.post("/api/warm", json={"on": True}).status_code, 401
            )
            auth = {"Authorization": f"Bearer {TOKEN}"}
            self.assertEqual(
                client.get("/api/warm", headers=auth).json(), {"on": False}
            )
            on = client.post("/api/warm", json={"on": True, "hours": 2}, headers=auth)
            self.assertTrue(on.json()["on"])
            self.assertEqual(backends[0].settings["min_containers"], 1)
            off = client.post("/api/warm", json={"on": False}, headers=auth)
            self.assertEqual(off.json(), {"on": False})
            self.assertEqual(backends[0].settings, STATIC)
            self.assertEqual(
                client.post(
                    "/api/warm", json={"on": True, "hours": 100}, headers=auth
                ).status_code,
                422,
            )


if __name__ == "__main__":
    unittest.main()
