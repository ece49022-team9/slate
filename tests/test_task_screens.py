import asyncio
import io
import json
import os
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from PIL import Image
from slate.app import app
from slate.screen.bitmaps import pixel_art
from slate.tasks.judge import RunTrace
from slate.tasks.records import Outcome, TurnRecord
from slate.tasks.service import Scope
from slate.visuals import cards as compose
from slate.visuals.market import Instrument, yahoo_series
from slate.visuals.preview import screen_png
from slate.visuals.saved_screens import SavedScreens, resolve_directory, valid_id
from slate.weather import Forecast, Hour, weather_card
from test_visual_turns import ART, CAT, STOCK, CallsTools, spoken_turn, use_fakes
from test_voice_session import cloud

CHANGE = {"X-Slate-Request": "1"}
MARKET = Path(__file__).parent / "fixtures/visuals/market"


def setUpModule():
    backends = patch("slate.voice.session.speech_backends", return_value={})
    backends.start()
    unittest.addModuleCleanup(backends.stop)


@contextmanager
def service(env: dict[str, str] | None = None):
    values = {
        "SLATE_DEVICES": "memory",
        "SLATE_LEDGER": "memory",
        "SLATE_SCREENS": "",
        "SLATE_PUBLIC_URL": "",
        **(env or {}),
    }
    with (
        patch.dict(os.environ, values),
        TestClient(app, base_url="https://slate.test") as client,
    ):
        client.app.state.voice.weather = None
        yield client


def sign_in(client: TestClient) -> None:
    invite = asyncio.run(client.app.state.devices.invite())
    response = client.post(
        "/api/owner/session", json={"invite": invite}, headers=CHANGE
    )
    assert response.status_code == 204, response.text


def sample_chart_card() -> dict:
    data = json.loads((MARKET / "yahoo-aapl-week.json").read_text())
    series = yahoo_series(data, Instrument("AAPL", "Apple Inc.", "stock"), "week", 0)
    return compose.stock_chart(series)


def sample_forecast() -> Forecast:
    return Forecast(
        place="West Lafayette",
        region="Indiana",
        country="United States",
        latitude=40.4259,
        longitude=-86.9081,
        timezone="America/Indiana/Indianapolis",
        local_time="2026-12-03T14:00",
        unit="fahrenheit",
        temp=68,
        high=72,
        low=54,
        sky="clear",
        text="Sunny",
        hours=[
            Hour(at="2p", sky="clear", text="Clear", temp=70),
            Hour(at="5p", sky="partly_cloudy", text="Partly cloudy", temp=69),
            Hour(at="8p", sky="night", text="Clear", temp=61),
            Hour(at="11p", sky="night", text="Clear", temp=56),
        ],
        source="Open-Meteo",
    )


def sample_weather_card() -> dict:
    card = weather_card("turn-weather-1", [sample_forecast()])
    assert card is not None
    return card


def sample_image_card() -> tuple[dict, bytes]:
    bitmap = pixel_art(
        [CAT],
        {"k": "#2B2118", "o": "#F2A541", "w": "#FFFFFF", "p": "#FF7AA2"},
        4,
    )
    card = compose.card(
        "image",
        {
            "layout": "art",
            "title": "Cat",
            "caption": "Pixel cat",
            "bitmap": bitmap.meta("check"),
        },
    )
    return card, bitmap.blob


def assert_tft_png(case: unittest.TestCase, payload: bytes) -> None:
    case.assertTrue(payload.startswith(b"\x89PNG\r\n\x1a\n"))
    with Image.open(io.BytesIO(payload)) as image:
        case.assertEqual(image.size, (240, 320))


class SavedScreensUnitTests(unittest.TestCase):
    def test_screen_png_and_saved_screens_for_chart_weather_and_image_cards(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = SavedScreens(Path(tmp) / "screens", limit=5)

            chart_card = sample_chart_card()
            self.assertTrue(store.save_card("task_chart", chart_card))
            self.assertTrue(store.has("task_chart"))
            chart_png = store.load("task_chart")
            self.assertIsNotNone(chart_png)
            assert_tft_png(self, chart_png)

            w_card = sample_weather_card()
            self.assertTrue(store.save_card("task_weather", w_card))
            weather_png = store.load("task_weather")
            self.assertIsNotNone(weather_png)
            assert_tft_png(self, weather_png)

            img_card, blob = sample_image_card()
            self.assertFalse(store.save_card("task_image_missing_blob", img_card, None))
            self.assertFalse(store.has("task_image_missing_blob"))
            self.assertTrue(store.save_card("task_image", img_card, blob))
            img_png = store.load("task_image")
            self.assertIsNotNone(img_png)
            assert_tft_png(self, img_png)

            self.assertTrue((Path(tmp) / "screens" / "task_chart.png").is_file())
            self.assertTrue((Path(tmp) / "screens" / "task_weather.png").is_file())
            self.assertTrue((Path(tmp) / "screens" / "task_image.png").is_file())

    def test_file_store_prunes_oldest_beyond_limit_and_rejects_bad_ids(self):
        png = screen_png(sample_chart_card(), None)
        assert png is not None
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / "screens"
            store = SavedScreens(directory, limit=3)
            for idx in range(5):
                self.assertTrue(store.save(f"t{idx}", png))
                target = directory / f"t{idx}.png"
                os.utime(target, (1_700_000_000 + idx, 1_700_000_000 + idx))
            kept = sorted(p.stem for p in directory.glob("*.png"))
            self.assertEqual(kept, ["t2", "t3", "t4"])

            for bad in ("", "..", "../etc/passwd", "a/b", "t1.png", "a\\b", "a b"):
                self.assertFalse(valid_id(bad))
                self.assertFalse(store.save(bad, png))
                self.assertFalse(store.has(bad))
                self.assertIsNone(store.load(bad))

    def test_resolve_directory_uses_ledger_or_devices_file_or_memory(self):
        self.assertEqual(
            resolve_directory("", "file:/data/slate/ledger.json", "memory"),
            Path("/data/slate/screens"),
        )
        self.assertEqual(
            resolve_directory("", "modal:slate-ledger", "file:/data/slate/devices.json"),
            Path("/data/slate/screens"),
        )
        self.assertIsNone(resolve_directory("", "memory", "memory"))
        self.assertIsNone(resolve_directory("memory", "file:/data/slate/ledger.json", ""))


class OwnerTaskScreenApiTests(unittest.TestCase):
    def test_owner_task_screen_endpoint_auth_png_and_404_cases(self):
        with service() as client:
            ledger = client.app.state.tasks.ledger
            chart = sample_chart_card()
            img_card, blob = sample_image_card()

            async def seed() -> tuple[str, str, str]:
                t_chart = await ledger.accept(
                    title="Check Apple stock",
                    request="Check AAPL stock price",
                    read_only=True,
                )
                await ledger.begin(t_chart.id)
                await client.app.state.tasks.save_card_screen(
                    chart, task_id=t_chart.id
                )
                await ledger.finish(
                    t_chart.id, Outcome(kind="finished", summary="Apple is up.")
                )

                t_plain = await ledger.accept(
                    title="Send reminder",
                    request="Send a quick note",
                    read_only=True,
                )
                await ledger.begin(t_plain.id)
                await ledger.finish(
                    t_plain.id, Outcome(kind="finished", summary="Done.")
                )

                t_linked = await ledger.accept(
                    title="Draw pixel cat",
                    request="Draw a pixel art cat",
                    read_only=True,
                )
                await ledger.begin(t_linked.id)
                await ledger.finish(
                    t_linked.id, Outcome(kind="finished", summary="Drew a cat.")
                )
                record = TurnRecord(
                    id="r_linked_turn_1",
                    turn_id="turn-linked-1",
                    title="Draw pixel cat",
                    request="Draw a pixel art cat",
                    boot="",
                    started_at=100.0,
                    state="handed_off",
                    task_id=t_linked.id,
                    has_screen=True,
                )
                await ledger.open_turn(record)
                self.assertTrue(
                    client.app.state.tasks.screens.save_card(
                        record.id, img_card, blob
                    )
                )
                return t_chart.id, t_plain.id, t_linked.id

            chart_id, plain_id, linked_id = asyncio.run(seed())

            unauth = client.get(f"/api/owner/tasks/{chart_id}/screen.png")
            self.assertEqual(unauth.status_code, 401)

            sign_in(client)

            listed = client.get("/api/owner/tasks")
            self.assertEqual(listed.status_code, 200)
            by_id = {item["id"]: item for item in listed.json()["tasks"]}
            self.assertTrue(by_id[chart_id]["has_screen"])
            self.assertFalse(by_id[plain_id]["has_screen"])
            self.assertTrue(by_id[linked_id]["has_screen"])

            stored = asyncio.run(ledger.task(chart_id))
            self.assertIsNotNone(stored)
            self.assertTrue(stored.has_screen)

            ok = client.get(f"/api/owner/tasks/{chart_id}/screen.png")
            self.assertEqual(ok.status_code, 200)
            self.assertEqual(ok.headers["content-type"], "image/png")
            self.assertEqual(ok.headers["cache-control"], "private, max-age=3600")
            assert_tft_png(self, ok.content)

            linked_ok = client.get(f"/api/owner/tasks/{linked_id}/screen.png")
            self.assertEqual(linked_ok.status_code, 200)
            self.assertEqual(linked_ok.headers["content-type"], "image/png")
            assert_tft_png(self, linked_ok.content)

            missing = client.get(f"/api/owner/tasks/{plain_id}/screen.png")
            self.assertEqual(missing.status_code, 404)

            unknown = client.get("/api/owner/tasks/does-not-exist/screen.png")
            self.assertEqual(unknown.status_code, 404)

            traversal = client.get("/api/owner/tasks/..%2F..%2Fetc%2Fpasswd/screen.png")
            self.assertEqual(traversal.status_code, 404)

            dot_id = client.get("/api/owner/tasks/bad.name/screen.png")
            self.assertEqual(dot_id.status_code, 404)

    def test_background_task_visual_and_weather_tools_save_screen(self):
        with service() as client:
            sign_in(client)
            tasks = client.app.state.tasks
            chart = sample_chart_card()
            forecast = sample_forecast()

            async def run_scopes() -> tuple[str, str]:
                t_viz = await tasks.ledger.accept(
                    title="Stock check",
                    request="Check AAPL",
                    read_only=True,
                )
                await tasks.ledger.begin(t_viz.id)
                tasks.open_scope(
                    "scope-viz",
                    Scope(kind="task", trace=RunTrace(read_only=True), task_id=t_viz.id),
                )
                shown = await tasks.visual("scope-viz", chart, None)
                self.assertFalse(shown)
                tasks.close_scope("scope-viz")
                await tasks.ledger.finish(
                    t_viz.id, Outcome(kind="finished", summary="Checked stock.")
                )

                t_wx = await tasks.ledger.accept(
                    title="Weather check",
                    request="Check Purdue weather",
                    read_only=True,
                )
                await tasks.ledger.begin(t_wx.id)
                tasks.open_scope(
                    "scope-wx",
                    Scope(kind="task", trace=RunTrace(read_only=True), task_id=t_wx.id),
                )
                await tasks.weather("scope-wx", forecast)
                tasks.close_scope("scope-wx")
                await tasks.ledger.finish(
                    t_wx.id, Outcome(kind="finished", summary="65 and clear.")
                )
                return t_viz.id, t_wx.id

            viz_id, wx_id = asyncio.run(run_scopes())

            listed = client.get("/api/owner/tasks").json()["tasks"]
            by_id = {item["id"]: item for item in listed}
            self.assertTrue(by_id[viz_id]["has_screen"])
            self.assertTrue(by_id[wx_id]["has_screen"])

            for task_id in (viz_id, wx_id):
                resp = client.get(f"/api/owner/tasks/{task_id}/screen.png")
                self.assertEqual(resp.status_code, 200)
                assert_tft_png(self, resp.content)

    def test_voice_turn_persists_rendered_screen_for_turn_record(self):
        agent = CallsTools([STOCK, ART])
        with cloud(agent) as client:
            use_fakes(client)
            spoken_turn(client)
            turns = asyncio.run(client.app.state.tasks.ledger.turns())
            self.assertEqual(len(turns), 1)
            record = turns[0]
            self.assertTrue(record.has_screen)
            png = client.app.state.tasks.screens.load(record.id)
            self.assertIsNotNone(png)
            assert_tft_png(self, png)
