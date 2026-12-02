import json
import unittest
from functools import partial
from pathlib import Path
from unittest.mock import patch

import httpx
from slate.app import app
from slate.home import Spot
from slate.screen.cards import verdict
from slate.voice.live import BACKEND_CONTEXT, LiveCall
from slate.weather import GEOCODE, Weather
from test_live import RATE, FakeLive
from test_voice_session import AUTH, FakeAgent, cloud, receive_until_final

FIXTURES = Path(__file__).parent / "fixtures/weather"
WEATHER_TOOL = "mcp_slate_device_get_weather"


def setUpModule():
    backends = patch("slate.voice.session.speech_backends", return_value={})
    backends.start()
    unittest.addModuleCleanup(backends.stop)


def recorded(request: httpx.Request) -> httpx.Response:
    if str(request.url).startswith(GEOCODE):
        known = {
            "San Francisco": "geocode-san-francisco.json",
            "Paris": "geocode-paris.json",
        }
        name = known.get(request.url.params["name"])
        if name is None:
            return httpx.Response(200, json={})
    else:
        name = "forecast-san-francisco.json"
    return httpx.Response(200, json=json.loads((FIXTURES / name).read_text()))


def use_recorded_weather(client, seen=None) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        return recorded(request)

    weather = Weather(httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    client.app.state.weather = weather
    client.app.state.voice.weather = weather


LAFAYETTE = Spot(
    city="West Lafayette",
    region="Indiana",
    country="United States",
    latitude=40.425869,
    longitude=-86.908066,
).place()


def set_home(client, place=LAFAYETTE) -> None:
    client.portal.call(client.app.state.devices.set_bench_home, place)


def scope_of(device_context: str) -> str:
    return device_context.split("opaque scope is ", 1)[1].split(".", 1)[0]


class AsksWeather(FakeAgent):
    def __init__(self, places=("San Francisco, CA",), reply=None) -> None:
        super().__init__(reply or "It's partly sunny and 57 in San Francisco.")
        self.places = places
        self.answers = []

    async def run(self, message, progress, *, device_context, place=None):
        self.messages.append(message)
        scope = scope_of(device_context)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://slate"
        ) as client:
            for place in self.places:
                await progress({"type": "tool.started", "tool": WEATHER_TOOL})
                response = await client.post(
                    "/api/weather",
                    json={"place": place},
                    headers={"Authorization": f"Bearer {scope}"},
                )
                self.answers.append((response.status_code, response.json()))
                await progress(
                    {
                        "type": "tool.completed",
                        "tool": WEATHER_TOOL,
                        "preview": response.text[:200],
                    }
                )
        await progress({"type": "reply.delta", "delta": self.reply})
        await progress({"type": "answer.complete", "text": self.reply})
        return self.reply


def spoken_turn(client):
    with client.websocket_connect("/api/device/socket", headers=AUTH) as socket:
        socket.send_text(json.dumps({"type": "hello", "rate": 16000}))
        socket.send_text(json.dumps({"type": "start", "turn_id": "turn-weather-1"}))
        json.loads(socket.receive_text())
        socket.send_bytes(b"\x10\x00" * 320)
        socket.send_text(json.dumps({"type": "end", "turn_id": "turn-weather-1"}))
        return receive_until_final(socket)[0]


class SpokenWeatherTurnTests(unittest.TestCase):
    def test_a_weather_answer_sends_its_card_for_the_turn_before_the_reply(self):
        agent = AsksWeather()
        with cloud(agent) as client:
            use_recorded_weather(client)
            events = spoken_turn(client)
            latest = client.app.state.voice.latest[None][1]
        status, told = agent.answers[0]
        self.assertEqual(status, 200)
        self.assertEqual(told["place"], "San Francisco, California, United States")
        cards = [event for event in events if event["type"] == "card"]
        self.assertEqual(len(cards), 1)
        card = cards[0]
        self.assertEqual(verdict(card), "show")
        self.assertEqual(card["turn_id"], "turn-weather-1")
        self.assertEqual(card["kind"], "weather")
        self.assertEqual(card["data"]["place"], "San Francisco")
        self.assertEqual(card["data"]["temp"], told["temperature"])
        self.assertEqual(card["data"]["high"], told["high_today"])
        self.assertEqual(card["data"]["low"], told["low_today"])
        kinds = [event["type"] for event in events]
        self.assertLess(kinds.index("card"), kinds.index("outcome"))
        tool = next(event for event in events if event["type"] == "tool")
        self.assertEqual(tool["label"], "Checking the forecast")
        self.assertEqual(latest["card"], card)
        self.assertEqual(latest["transcript"], "What is seven plus five?")
        self.assertEqual(events[-1]["text"], agent.reply)

    def test_the_same_place_twice_keeps_one_weather_card(self):
        agent = AsksWeather(places=("San Francisco, CA", "San Francisco, California"))
        with cloud(agent) as client:
            use_recorded_weather(client)
            events = spoken_turn(client)
        cards = [event for event in events if event["type"] == "card"]
        self.assertEqual([card["kind"] for card in cards], ["weather", "weather"])
        self.assertEqual(cards[0]["data"], cards[1]["data"])

    def test_two_places_end_on_one_list_card(self):
        agent = AsksWeather(places=("San Francisco, CA", "Paris, France"))
        with cloud(agent) as client:
            use_recorded_weather(client)
            events = spoken_turn(client)
            latest = client.app.state.voice.latest[None][1]
        cards = [event for event in events if event["type"] == "card"]
        self.assertEqual([card["kind"] for card in cards], ["weather", "list"])
        self.assertEqual(
            [item["title"] for item in cards[1]["data"]["items"]],
            ["San Francisco", "Paris"],
        )
        self.assertTrue(all(verdict(card) == "show" for card in cards))
        self.assertEqual(latest["card"], cards[1])

    def test_a_place_the_service_does_not_know_sends_no_card(self):
        agent = AsksWeather(places=("Qqqzz",), reply="I couldn't find that place.")
        with cloud(agent) as client:
            use_recorded_weather(client)
            events = spoken_turn(client)
            latest = client.app.state.voice.latest[None][1]
        self.assertEqual(agent.answers[0][0], 422)
        self.assertIn("Couldn't find", agent.answers[0][1]["detail"])
        self.assertNotIn("card", [event["type"] for event in events])
        self.assertNotIn("card", latest)

    def test_an_answer_without_weather_is_unchanged(self):
        agent = FakeAgent()
        with cloud(agent) as client:
            events = spoken_turn(client)
            latest = client.app.state.voice.latest[None][1]
        self.assertEqual(
            [event["type"] for event in events],
            ["transcript", "transcript", "reply", "outcome", "reply"],
        )
        self.assertEqual(
            sorted(latest), ["endpoint", "origin", "reply", "timing", "transcript"]
        )


class HomeWeatherTests(unittest.TestCase):
    def test_no_place_named_uses_the_home_at_city_level(self):
        agent = AsksWeather(places=("",), reply="It's 57 at home.")
        seen = []
        with cloud(agent) as client:
            use_recorded_weather(client, seen)
            set_home(client)
            events = spoken_turn(client)
        status, told = agent.answers[0]
        self.assertEqual(status, 200)
        self.assertEqual(told["place"], "West Lafayette, Indiana, United States")
        self.assertEqual(told["unit"], "fahrenheit")
        forecast = [r for r in seen if not str(r.url).startswith(GEOCODE)]
        self.assertEqual(len(seen), 1)
        self.assertEqual(forecast[0].url.params["latitude"], "40.43")
        self.assertEqual(forecast[0].url.params["longitude"], "-86.91")
        card = next(event for event in events if event["type"] == "card")
        self.assertEqual(verdict(card), "show")
        self.assertEqual(card["turn_id"], "turn-weather-1")
        self.assertEqual(card["data"]["place"], "West Lafayette")

    def test_a_named_place_wins_over_the_home(self):
        agent = AsksWeather(places=("San Francisco, CA",))
        with cloud(agent) as client:
            use_recorded_weather(client)
            set_home(client)
            events = spoken_turn(client)
        card = next(event for event in events if event["type"] == "card")
        self.assertEqual(card["data"]["place"], "San Francisco")

    def test_no_place_and_no_home_asks_for_a_city_and_sends_no_card(self):
        agent = AsksWeather(places=("",), reply="Which city are you in?")
        with cloud(agent) as client:
            use_recorded_weather(client)
            events = spoken_turn(client)
        status, told = agent.answers[0]
        self.assertEqual(status, 422)
        self.assertIn("set_home_location", told["detail"])
        self.assertNotIn("card", [event["type"] for event in events])

    def test_a_home_outside_the_us_defaults_to_celsius(self):
        paris = Spot(
            city="Paris", country="France", latitude=48.8534, longitude=2.3488
        ).place()
        agent = AsksWeather(places=("",))
        seen = []
        with cloud(agent) as client:
            use_recorded_weather(client, seen)
            set_home(client, paris)
            spoken_turn(client)
        self.assertEqual(seen[0].url.params["temperature_unit"], "celsius")
        self.assertEqual(agent.answers[0][1]["unit"], "celsius")


BOARD_HELLO = json.dumps({"type": "hello", "rate": 16000, "mcu": "esp32s3"})


def first_glance(socket) -> dict:
    while True:
        frame = json.loads(socket.receive_text())
        if frame.get("type") == "glance":
            return frame


class GlanceTests(unittest.TestCase):
    def test_a_board_with_a_home_gets_its_home_weather_on_the_idle_glance(self):
        seen = []
        with cloud(FakeAgent()) as client:
            use_recorded_weather(client, seen)
            set_home(client)
            with client.websocket_connect("/api/device/socket", headers=AUTH) as socket:
                socket.send_text(BOARD_HELLO)
                frame = first_glance(socket)
        self.assertEqual(verdict(frame), "show")
        self.assertEqual(frame["tz"], "EST5EDT,M3.2.0,M11.1.0")
        self.assertEqual(frame["ttl_s"], 1800)
        recorded_now = json.loads(
            (FIXTURES / "forecast-san-francisco.json").read_text()
        )
        self.assertEqual(
            frame["weather"]["temp"], round(recorded_now["current"]["temperature_2m"])
        )
        self.assertIn(frame["weather"]["sky"], ("partly_cloudy", "night"))
        self.assertEqual(seen[0].url.params["latitude"], "40.43")

    def test_a_board_without_a_home_keeps_todays_time_zone_glance(self):
        seen = []
        with cloud(FakeAgent()) as client:
            use_recorded_weather(client, seen)
            with client.websocket_connect("/api/device/socket", headers=AUTH) as socket:
                socket.send_text(BOARD_HELLO)
                frame = first_glance(socket)
        self.assertEqual(
            frame, {"type": "glance", "tz": "EST5EDT,M3.2.0,M11.1.0", "ttl_s": 60}
        )
        self.assertEqual(seen, [])


class GlanceRefreshTests(unittest.IsolatedAsyncioTestCase):
    def board(self, homes, weather):
        from unittest.mock import AsyncMock, Mock

        from slate.voice.session import Hello, VoiceSession

        with patch(
            "slate.voice.session.create_agent", return_value=Mock(pending=set())
        ):
            return VoiceSession(
                Mock(send_text=AsyncMock(), send_bytes=AsyncMock(), close=AsyncMock()),
                Hello(type="hello", mcu="esp32s3"),
                homes=homes,
                weather=weather,
            )

    def sent(self, board) -> list[dict]:
        return [json.loads(c.args[0]) for c in board.socket.send_text.await_args_list]

    async def test_refresh_sends_nothing_without_a_home(self):
        async def homes(device_id):
            return None

        board = self.board(
            homes, Weather(httpx.AsyncClient(transport=httpx.MockTransport(recorded)))
        )
        await board.send_glance(refresh=True)
        self.assertEqual(self.sent(board), [])

    async def test_a_failed_refresh_keeps_the_weather_glance_already_shown(self):
        home = {"place": LAFAYETTE}
        up = {"ok": True}

        async def homes(device_id):
            return home["place"]

        def handler(request):
            if not up["ok"]:
                return httpx.Response(503)
            return recorded(request)

        board = self.board(
            homes, Weather(httpx.AsyncClient(transport=httpx.MockTransport(handler)))
        )
        await board.send_glance()
        up["ok"] = False
        await board.send_glance(refresh=True)
        frames = self.sent(board)
        self.assertEqual(len(frames), 1)
        self.assertIn("weather", frames[0])
        home["place"] = Spot(
            city="Phoenix", country="United States", latitude=33.45, longitude=-112.07
        ).place()
        await board.send_glance()
        frames = self.sent(board)
        self.assertEqual(frames[-1], {"type": "glance", "tz": "MST7", "ttl_s": 60})


class WeatherRouteTests(unittest.TestCase):
    def test_the_route_needs_an_open_scope(self):
        with cloud(FakeAgent()) as client:
            use_recorded_weather(client)
            missing = client.post("/api/weather", json={"place": "San Francisco"})
            ended = client.post(
                "/api/weather",
                json={"place": "San Francisco"},
                headers={"Authorization": "Bearer no-such-scope"},
            )
            odd = client.post(
                "/api/weather",
                json={"place": "San Francisco", "unit": "kelvin"},
                headers={"Authorization": "Bearer no-such-scope"},
            )
        self.assertEqual(missing.status_code, 401)
        self.assertEqual(ended.status_code, 409)
        self.assertEqual(odd.status_code, 422)


class TaskScopeTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_background_task_lookup_is_recorded_without_a_card(self):
        from slate.agent import create_task_agent
        from slate.tasks.judge import RunTrace
        from slate.tasks.service import Scope, Tasks
        from slate.weather import forecast_from

        tasks = Tasks.in_memory(create_task_agent)
        notices = []

        async def notice(kind, detail):
            notices.append(kind)

        place = json.loads((FIXTURES / "geocode-san-francisco.json").read_text())
        data = json.loads((FIXTURES / "forecast-san-francisco.json").read_text())
        forecast = forecast_from(place["results"][0], data, "fahrenheit")
        tasks.open_scope(
            "task-scope", Scope(kind="task", trace=RunTrace(), notice=notice)
        )
        tasks.open_scope(
            "turn-scope", Scope(kind="turn", trace=RunTrace(), notice=notice)
        )
        await tasks.weather("task-scope", forecast)
        await tasks.weather("turn-scope", forecast)
        self.assertEqual(notices, ["weather"])
        self.assertEqual(tasks.scope("task-scope").weather, [forecast])


class LiveWeatherTests(unittest.TestCase):
    def test_a_live_call_weather_answer_sends_its_card_for_the_call(self):
        agent = AsksWeather(reply="It's 57 and partly cloudy in San Francisco.")
        live = FakeLive(ask_after=RATE)
        events = []
        with (
            cloud(agent) as client,
            patch(
                "slate.voice.session.LiveCall", partial(LiveCall, client=live.client())
            ),
        ):
            use_recorded_weather(client)
            with client.websocket_connect("/api/device/socket", headers=AUTH) as socket:
                socket.send_text(
                    json.dumps({"type": "hello", "rate": RATE, "speaker_rate": RATE})
                )
                socket.send_text(json.dumps({"type": "live"}))
                started = json.loads(socket.receive_text())
                for _ in range(40):
                    socket.send_bytes(b"\x10\x00" * 320)
                while not any(event["type"] == "card" for event in events):
                    message = socket.receive()
                    if message.get("text") is not None:
                        events.append(json.loads(message["text"]))
                socket.send_text(json.dumps({"type": "hangup"}))
                while events[-1]["type"] != "live":
                    message = socket.receive()
                    if message.get("text") is not None:
                        events.append(json.loads(message["text"]))
                latest = client.app.state.voice.latest[None][1]
        card = next(event for event in events if event["type"] == "card")
        self.assertEqual(verdict(card), "show")
        self.assertEqual(card["turn_id"], started["call_id"])
        self.assertEqual(card["data"]["place"], "San Francisco")
        tools = [event for event in events if event["type"] == "tool"]
        self.assertIn("Checking the forecast", [tool.get("label") for tool in tools])
        self.assertEqual(latest["card"], card)
        self.assertEqual(latest["reply"], agent.reply)
        self.assertFalse(latest["transcript"].startswith(BACKEND_CONTEXT.strip()))


if __name__ == "__main__":
    unittest.main()
