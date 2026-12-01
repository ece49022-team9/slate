import base64
import json
import time
import unittest
import zlib
from pathlib import Path
from unittest.mock import patch

import httpx
from slate.app import app
from slate.screen.bitmaps import unpack
from slate.screen.cards import verdict
from slate.visuals.market import Instrument, MarketError, yahoo_series
from slate.visuals.preview import PICTURES, screen_png
from slate.visuals.routes import Visuals
from slate.visuals.sports import Sports
from slate.voice.session import VISUAL_LABELS, reads_only
from test_voice_session import AUTH, FakeAgent, cloud, receive_until_final
from test_weather_turns import scope_of

MARKET = Path(__file__).parent / "fixtures/visuals/market"
SPORTS = Path(__file__).parent / "fixtures/visuals/sports"
CAT = [
    "..kk..kk..",
    ".kook.kook",
    ".koooooook",
    ".kowookwok",
    ".kooopoook",
    "..koooook.",
    "...kkkkk..",
]
PNG = Path(__file__).parent / "fixtures/visuals/picture.png"


def setUpModule():
    backends = patch("slate.voice.session.speech_backends", return_value={})
    backends.start()
    unittest.addModuleCleanup(backends.stop)


class FakeMarket:
    def __init__(self):
        self.asked = []

    async def series(self, query, span):
        self.asked.append((query, span))
        if query == "Nowhere Corp":
            raise MarketError("I couldn't find a stock called Nowhere Corp")
        data = json.loads((MARKET / "yahoo-aapl-week.json").read_text())
        return yahoo_series(data, Instrument("AAPL", "Apple Inc.", "stock"), "week", 0)

    async def close(self):
        return None


def picture_server(request: httpx.Request) -> httpx.Response:
    if "nominatim" in str(request.url):
        return httpx.Response(503)
    if "geocoding" in str(request.url):
        place = Path(__file__).parent / "fixtures/weather/geocode-san-francisco.json"
        return httpx.Response(200, json=json.loads(place.read_text()))
    return httpx.Response(
        200, content=PNG.read_bytes(), headers={"content-type": "image/png"}
    )


def recorded_sports(request: httpx.Request) -> httpx.Response:
    url = str(request.url)
    if "standings" in url:
        name = "espn-eng1-standings.json"
    elif url.endswith("/teams") or "/teams?" in url:
        name = "espn-eng1-teams.json"
    else:
        return httpx.Response(404, json={})
    return httpx.Response(200, json=json.loads((SPORTS / name).read_text()))


def use_fakes(client, market=None):
    client.app.state.visuals = Visuals(
        market=market or FakeMarket(),
        sports=Sports(
            httpx.AsyncClient(transport=httpx.MockTransport(recorded_sports)),
            clock=lambda: 1796097600,
        ),
    )


class CallsTools(FakeAgent):
    def __init__(self, calls, reply="Here it is."):
        super().__init__(reply)
        self.calls = calls
        self.answers = []

    async def run(self, message, progress, *, device_context, place=None):
        self.messages.append(message)
        scope = scope_of(device_context)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://slate"
        ) as client:
            for tool, path, body in self.calls:
                await progress({"type": "tool.started", "tool": tool})
                response = await client.post(
                    path, json=body, headers={"Authorization": f"Bearer {scope}"}
                )
                self.answers.append((response.status_code, response.json()))
        await progress({"type": "reply.delta", "delta": self.reply})
        await progress({"type": "answer.complete", "text": self.reply})
        return self.reply


def spoken_turn(client, cards=2):
    hello = {"type": "hello", "rate": 16000}
    if cards:
        hello["cards"] = cards
    with client.websocket_connect("/api/device/socket", headers=AUTH) as socket:
        socket.send_text(json.dumps(hello))
        socket.send_text(json.dumps({"type": "start", "turn_id": "turn-viz-1"}))
        json.loads(socket.receive_text())
        socket.send_bytes(b"\x10\x00" * 320)
        socket.send_text(json.dumps({"type": "end", "turn_id": "turn-viz-1"}))
        return receive_until_final(socket)[0]


STOCK = ("mcp_slate_device_show_stock", "/api/visuals/stock", {"query": "Apple"})
ART = (
    "mcp_slate_device_show_pixel_art",
    "/api/visuals/pixel_art",
    {
        "palette": {"k": "#2B2118", "o": "#F2A541", "w": "#FFFFFF", "p": "#FF7AA2"},
        "frames": [CAT],
        "title": "Cat",
    },
)


class ReadOnlyTests(unittest.TestCase):
    def test_every_visual_tool_only_reads_so_speech_is_not_held(self):
        for name in VISUAL_LABELS:
            self.assertTrue(reads_only(f"mcp_slate_device_{name}"), name)


class VisualTurnTests(unittest.TestCase):
    def test_a_stock_answer_draws_a_chart_from_the_fetched_prices(self):
        agent = CallsTools([STOCK])
        with cloud(agent) as client:
            use_fakes(client)
            events = spoken_turn(client)
        status, told = agent.answers[0]
        self.assertEqual(status, 200)
        self.assertTrue(told["shown"])
        cards = [event for event in events if event["type"] == "card"]
        self.assertEqual(len(cards), 1)
        card = cards[0]
        self.assertEqual(verdict(card), "show")
        self.assertEqual((card["turn_id"], card["kind"]), ("turn-viz-1", "chart"))
        self.assertTrue(card["data"]["value"].startswith("$"))
        self.assertIn(f"{abs(told['change_percent']):.1f}%", card["data"]["change"])
        self.assertTrue(card["data"]["source"].startswith(told["source"]))
        tool = next(event for event in events if event["type"] == "tool")
        self.assertEqual(tool["label"], "Getting prices")
        kinds = [event["type"] for event in events]
        self.assertLess(kinds.index("card"), kinds.index("outcome"))

    def test_old_firmware_never_receives_a_visual_card(self):
        agent = CallsTools([STOCK, ART])
        with cloud(agent) as client:
            use_fakes(client)
            events = spoken_turn(client, cards=0)
        self.assertEqual([e for e in events if e["type"] in ("card", "bitmap")], [])
        for status, told in agent.answers:
            self.assertEqual(status, 200)
            self.assertFalse(told["shown"])
            self.assertIn("can't show", told["note"])

    def test_pixel_art_sends_its_chunks_before_its_card_on_the_same_turn(self):
        agent = CallsTools([ART])
        with cloud(agent) as client:
            use_fakes(client)
            events = spoken_turn(client)
        self.assertEqual(agent.answers[0][0], 200)
        chunks = [event for event in events if event["type"] == "bitmap"]
        card = next(event for event in events if event["type"] == "card")
        self.assertTrue(chunks)
        self.assertLess(events.index(chunks[-1]), events.index(card))
        for chunk in chunks:
            self.assertEqual(verdict(chunk), "show")
            self.assertEqual(chunk["turn_id"], "turn-viz-1")
            self.assertEqual(chunk["id"], card["data"]["bitmap"]["id"])
        blob = b"".join(base64.b64decode(chunk["data"]) for chunk in chunks)
        meta = card["data"]["bitmap"]
        self.assertEqual((len(blob), zlib.crc32(blob)), (meta["bytes"], meta["crc"]))
        palette, indices = unpack(meta, blob)
        self.assertEqual(indices.shape, (1, len(CAT), len(CAT[0])))
        self.assertEqual(int(indices[0, 0, 0]), meta["clear"])
        self.assertEqual(card["data"]["layout"], "art")
        png = screen_png(card, PICTURES.blob("turn-viz-1"))
        self.assertTrue(png.startswith(b"\x89PNG"))
        self.assertIsNone(screen_png(card, None))

    def test_a_picture_link_is_fetched_scaled_and_sent(self):
        link = (
            "mcp_slate_device_show_picture",
            "/api/visuals/picture",
            {"kind": "link", "query": "https://example.org/sunset.png"},
        )
        agent = CallsTools([link])
        with (
            cloud(agent) as client,
            patch("slate.visuals.pictures.public_address", return_value=True),
        ):
            use_fakes(client)
            client.app.state.visuals.pictures.client = httpx.AsyncClient(
                transport=httpx.MockTransport(picture_server)
            )
            events = spoken_turn(client)
        status, told = agent.answers[0]
        self.assertEqual(status, 200, told)
        card = next(event for event in events if event["type"] == "card")
        self.assertEqual(card["data"]["bitmap"]["w"], 224)
        self.assertEqual(card["data"]["source"], "example.org")

    def test_a_map_is_drawn_from_tiles_around_the_place(self):
        call = (
            "mcp_slate_device_show_picture",
            "/api/visuals/picture",
            {"kind": "map", "query": "San Francisco, CA"},
        )
        agent = CallsTools([call])
        with (
            cloud(agent) as client,
            patch("slate.visuals.pictures.public_address", return_value=True),
        ):
            use_fakes(client)
            client.app.state.visuals.pictures.client = httpx.AsyncClient(
                transport=httpx.MockTransport(picture_server)
            )
            events = spoken_turn(client)
        status, told = agent.answers[0]
        self.assertEqual(status, 200, told)
        card = next(event for event in events if event["type"] == "card")
        self.assertEqual(card["data"]["title"], "San Francisco")
        self.assertEqual(card["data"]["source"], "OpenStreetMap contributors")

    def test_a_landmark_map_is_centered_from_openstreetmap_search(self):
        def server(request: httpx.Request) -> httpx.Response:
            if "nominatim" in str(request.url):
                spot = {
                    "lat": "48.8582599",
                    "lon": "2.2945006",
                    "place_rank": 30,
                    "name": "Tour Eiffel",
                    "address": {"city": "Paris", "country": "France"},
                }
                return httpx.Response(200, json=[spot])
            return picture_server(request)

        call = (
            "mcp_slate_device_show_picture",
            "/api/visuals/picture",
            {"kind": "map", "query": "Eiffel Tower"},
        )
        agent = CallsTools([call])
        with (
            cloud(agent) as client,
            patch("slate.visuals.pictures.public_address", return_value=True),
        ):
            use_fakes(client)
            client.app.state.visuals.pictures.client = httpx.AsyncClient(
                transport=httpx.MockTransport(server)
            )
            events = spoken_turn(client)
        status, told = agent.answers[0]
        self.assertEqual(status, 200, told)
        card = next(event for event in events if event["type"] == "card")
        self.assertEqual(card["data"]["title"], "Tour Eiffel")
        self.assertEqual(card["data"]["caption"], "Paris")

    def test_a_private_address_is_refused(self):
        link = (
            "mcp_slate_device_show_picture",
            "/api/visuals/picture",
            {"kind": "link", "query": "http://169.254.169.254/latest/meta-data"},
        )
        agent = CallsTools([link])
        with cloud(agent) as client:
            use_fakes(client)
            events = spoken_turn(client)
        status, told = agent.answers[0]
        self.assertEqual(status, 422)
        self.assertIn("public website", told["detail"])
        self.assertEqual([e for e in events if e["type"] == "card"], [])

    def test_an_unknown_stock_is_an_error_and_draws_nothing(self):
        agent = CallsTools([("x", "/api/visuals/stock", {"query": "Nowhere Corp"})])
        with cloud(agent) as client:
            use_fakes(client)
            events = spoken_turn(client)
        self.assertEqual(agent.answers[0][0], 422)
        self.assertEqual([e for e in events if e["type"] == "card"], [])

    def test_standings_center_on_the_team_and_mark_it(self):
        call = (
            "mcp_slate_device_show_standings",
            "/api/visuals/standings",
            {"league": "Premier League", "team": "Arsenal"},
        )
        agent = CallsTools([call])
        with cloud(agent) as client:
            use_fakes(client)
            events = spoken_turn(client)
        status, told = agent.answers[0]
        self.assertEqual(status, 200, told)
        card = next(event for event in events if event["type"] == "card")
        marked = [row for row in card["data"]["rows"] if row.get("mark")]
        self.assertEqual(len(marked), 1)
        self.assertIn("Arsenal", marked[0]["cells"][0])
        self.assertEqual(told["rows"][0]["rank"], 1)

    def test_a_chart_from_given_numbers_needs_a_source(self):
        call = (
            "x",
            "/api/visuals/chart",
            {"title": "Steps", "values": [1, 2, 3], "style": "bar"},
        )
        agent = CallsTools([call])
        with cloud(agent) as client:
            use_fakes(client)
            spoken_turn(client)
        self.assertEqual(agent.answers[0][0], 422)


if __name__ == "__main__":
    time.tzset()
    unittest.main()
