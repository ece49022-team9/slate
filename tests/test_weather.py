import asyncio
import json
import unittest
from dataclasses import replace
from pathlib import Path

import httpx
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from slate.screen.assets import WEATHER
from slate.screen.cards import verdict
from slate.screen.fixtures import BASE
from slate.screen.host import Host
from slate.screen.screens import RESPOND, render
from slate.weather import (
    CONDITIONS,
    FORECAST,
    GEOCODE,
    Forecast,
    Hour,
    Weather,
    WeatherError,
    choose_place,
    condition,
    for_agent,
    forecast_from,
    glance,
    glance_text,
    hour_label,
    weather_card,
)

FIXTURES = Path(__file__).parent / "fixtures/weather"
HOST: Host | None = None


def fixture(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text())


def setUpModule() -> None:
    global HOST
    HOST = Host()


def tearDownModule() -> None:
    if HOST:
        HOST.close()


def stamp(day: int, hour: int, minute: int = 0) -> str:
    return f"2026-12-{day:02d}T{hour:02d}:{minute:02d}"


TEMPS = st.floats(-140, 260, allow_nan=False)
CODES = st.one_of(st.sampled_from(sorted(CONDITIONS)), st.integers(0, 120))


@st.composite
def open_meteo(draw) -> tuple[dict, dict]:
    name = draw(st.text(min_size=1, max_size=60))
    place = {
        "name": name,
        "admin1": draw(st.text(max_size=40)),
        "country": draw(st.text(max_size=40)),
        "latitude": draw(st.floats(-90, 90, allow_nan=False)),
        "longitude": draw(st.floats(-180, 180, allow_nan=False)),
    }
    hour = draw(st.integers(0, 23))
    minute = draw(st.sampled_from([0, 15, 30, 45]))
    times = [stamp(1 + step // 24, step % 24) for step in range(48)]
    hourly_temps = [
        draw(st.one_of(st.none(), TEMPS)) if draw(st.booleans()) else draw(TEMPS)
        for _ in times
    ]
    data = {
        "timezone": "America/Los_Angeles",
        "current": {
            "time": stamp(1, hour, minute),
            "temperature_2m": draw(TEMPS),
            "weather_code": draw(CODES),
            "is_day": draw(st.sampled_from([0, 1])),
        },
        "hourly": {
            "time": times,
            "temperature_2m": hourly_temps,
            "weather_code": [draw(CODES) for _ in times],
            "is_day": [draw(st.sampled_from([0, 1])) for _ in times],
        },
        "daily": {
            "time": ["2026-12-01", "2026-12-02"],
            "temperature_2m_max": [draw(TEMPS), draw(TEMPS)],
            "temperature_2m_min": [draw(TEMPS), draw(TEMPS)],
        },
    }
    return place, data


def scene_card(card: dict) -> dict:
    return {"kind": card["kind"], **card["data"]}


class ConditionTests(unittest.TestCase):
    def test_every_code_names_a_sky_the_device_draws(self):
        for code in range(0, 120):
            for day in (0, 1):
                sky, text = condition(code, day)
                self.assertIn(sky, WEATHER)
                self.assertTrue(0 < len(text) <= 24 and text.isascii())

    def test_clear_and_partly_cloudy_nights_use_the_moon(self):
        self.assertEqual(condition(0, 0), ("night", "Clear"))
        self.assertEqual(condition(2, 0), ("night", "Partly cloudy"))
        self.assertEqual(condition(2, 1), ("partly_cloudy", "Partly cloudy"))
        self.assertEqual(condition(63, 0), ("rain", "Rain"))
        self.assertEqual(condition(95, 1), ("storm", "Thunderstorm"))

    def test_a_missing_code_is_an_error_not_a_guess(self):
        for code in (None, "3", True):
            with self.assertRaises(WeatherError):
                condition(code)

    @settings(deadline=None)
    @given(st.integers(0, 23))
    def test_hour_labels_fit_the_card(self, hour):
        label = hour_label(stamp(1, hour))
        self.assertLessEqual(len(label), 4)
        self.assertRegex(label, r"^(1[0-2]|[1-9])(AM|PM)$")


class PlaceTests(unittest.TestCase):
    def test_a_bare_name_takes_the_service_first_match(self):
        place = choose_place("Paris", fixture("geocode-paris.json")["results"])
        self.assertEqual(place["country_code"], "FR")

    def test_a_state_or_country_picks_the_right_place(self):
        results = fixture("geocode-paris.json")["results"]
        for query, region in (
            ("Paris, TX", "Texas"),
            ("Paris, Texas", "Texas"),
            ("paris, tennessee, usa", "Tennessee"),
            ("Paris, France", "Île-de-France Region"),
            ("Paris, FR", "Île-de-France Region"),
        ):
            self.assertEqual(choose_place(query, results)["admin1"], region, query)

    def test_a_qualifier_that_fits_nothing_is_not_swapped_for_another_place(self):
        results = fixture("geocode-paris.json")["results"]
        with self.assertRaises(WeatherError):
            choose_place("Paris, Ohio", results)
        with self.assertRaises(WeatherError):
            choose_place("Atlantis", [])
        with self.assertRaises(WeatherError):
            choose_place(" , ", results)


class RecordedForecastTests(unittest.TestCase):
    def setUp(self):
        place = fixture("geocode-san-francisco.json")["results"][0]
        self.forecast = forecast_from(
            place, fixture("forecast-san-francisco.json"), "fahrenheit"
        )

    def test_the_recorded_answer_becomes_a_full_forecast(self):
        data = fixture("forecast-san-francisco.json")
        forecast = self.forecast
        self.assertEqual(
            forecast.full_place, "San Francisco, California, United States"
        )
        self.assertEqual(forecast.temp, round(data["current"]["temperature_2m"]))
        self.assertEqual(len(forecast.hours), 4)
        self.assertTrue(forecast.low <= forecast.temp <= forecast.high)
        after = [
            stamp for stamp in data["hourly"]["time"] if stamp > forecast.local_time
        ]
        self.assertEqual(
            [hour.at for hour in forecast.hours],
            [hour_label(each) for each in after[:4]],
        )

    def test_the_card_carries_the_same_numbers_the_agent_hears(self):
        card = weather_card("turn-1", [self.forecast])
        told = for_agent(self.forecast)
        self.assertEqual(verdict(card), "show")
        self.assertEqual(card["turn_id"], "turn-1")
        self.assertEqual(card["kind"], "weather")
        data = card["data"]
        self.assertEqual(data["place"], "San Francisco")
        self.assertEqual(data["temp"], told["temperature"])
        self.assertEqual(data["high"], told["high_today"])
        self.assertEqual(data["low"], told["low_today"])
        self.assertEqual(data["text"], told["condition"])
        self.assertEqual(
            [hour["temp"] for hour in data["hours"]],
            [hour["temperature"] for hour in told["next_hours"]],
        )
        self.assertEqual(data["source"], "Open-Meteo")

    def test_the_device_parses_and_draws_the_recorded_card(self):
        card = weather_card("turn-1", [self.forecast])
        renderer = HOST.renderer()
        try:
            got, why = renderer.parse(card)
            self.assertEqual(got, "show", why)
            scene = replace(BASE, state=RESPOND, content="card", card=scene_card(card))
            frame = renderer.render(scene.frame, full=True)
            renderer.set(scene)
            frame = renderer.render(scene.frame, full=True)
            self.assertTrue((frame.pixels == render(scene).pixels()).all())
        finally:
            renderer.close()


class EmitterProperties(unittest.TestCase):
    def setUp(self):
        self.renderer = HOST.renderer()

    def tearDown(self):
        self.renderer.close()

    @settings(
        max_examples=200, deadline=None, suppress_health_check=[HealthCheck.too_slow]
    )
    @given(open_meteo(), st.sampled_from(["fahrenheit", "celsius"]))
    def test_any_forecast_gives_a_card_the_device_shows_or_no_card(self, answer, unit):
        place, data = answer
        forecast = forecast_from(place, data, unit)
        self.assertTrue(forecast.low <= forecast.temp <= forecast.high)
        self.assertLessEqual(len(forecast.hours), 4)
        card = weather_card("abc123", [forecast])
        in_range = all(
            -99 <= value <= 199
            for value in (forecast.temp, forecast.high, forecast.low)
        )
        if not in_range:
            self.assertIsNone(card)
            return
        self.assertIsNotNone(card)
        self.assertEqual(verdict(card), "show")
        got, why = self.renderer.parse(card)
        self.assertEqual(got, "show", why)
        self.assertEqual(card["turn_id"], "abc123")
        self.assertEqual(card["data"]["temp"], forecast.temp)
        self.assertEqual(card["data"]["sky"], forecast.sky)
        self.assertTrue(card["data"]["place"])
        self.assertLessEqual(len(json.dumps(card, separators=(",", ":"))), 1024)

    @settings(
        max_examples=60, deadline=None, suppress_health_check=[HealthCheck.too_slow]
    )
    @given(open_meteo())
    def test_the_device_draws_any_emitted_card_like_the_reference(self, answer):
        place, data = answer
        card = weather_card("t1", [forecast_from(place, data, "fahrenheit")])
        if card is None:
            return
        scene = replace(BASE, state=RESPOND, content="card", card=scene_card(card))
        self.renderer.set(scene)
        frame = self.renderer.render(scene.frame, full=True)
        self.assertTrue((frame.pixels == render(scene).pixels()).all())

    @settings(
        max_examples=100, deadline=None, suppress_health_check=[HealthCheck.too_slow]
    )
    @given(st.lists(open_meteo(), min_size=2, max_size=5))
    def test_several_places_become_one_list_card_or_the_last_place(self, answers):
        forecasts = [
            forecast_from(place, data, "fahrenheit") for place, data in answers
        ]
        card = weather_card("t2", forecasts)
        if card is None:
            return
        self.assertEqual(verdict(card), "show")
        got, why = self.renderer.parse(card)
        self.assertEqual(got, "show", why)
        latest = {}
        for each in forecasts:
            latest.pop(each.key, None)
            latest[each.key] = each
        shown = [
            each
            for each in latest.values()
            if all(-99 <= value <= 199 for value in (each.temp, each.high, each.low))
        ]
        if card["kind"] == "weather":
            self.assertEqual(len(shown), 1)
            self.assertEqual(card["data"]["temp"], shown[-1].temp)
        else:
            self.assertGreater(len(shown), 1)
            self.assertEqual(
                [item["lead"] for item in card["data"]["items"]],
                [f"{each.temp}F" for each in shown[:3]],
            )


class GlanceProperties(unittest.TestCase):
    def setUp(self):
        self.renderer = HOST.renderer()

    def tearDown(self):
        self.renderer.close()

    @settings(
        max_examples=120, deadline=None, suppress_health_check=[HealthCheck.too_slow]
    )
    @given(open_meteo(), st.sampled_from(["fahrenheit", "celsius"]))
    def test_any_home_forecast_gives_a_glance_the_device_takes(self, answer, unit):
        place, data = answer
        forecast = forecast_from(place, data, unit)
        frame = glance(forecast, "EST5EDT,M3.2.0,M11.1.0", 1800)
        self.assertEqual(verdict(frame), "show")
        got, why = self.renderer.parse(frame)
        self.assertEqual(got, "show", why)
        if -99 <= forecast.temp <= 199:
            self.assertEqual(frame["weather"]["temp"], forecast.temp)
            self.assertLessEqual(len(frame["weather"]["text"]), 24)
        else:
            self.assertNotIn("weather", frame)

    @settings(
        max_examples=40, deadline=None, suppress_health_check=[HealthCheck.too_slow]
    )
    @given(open_meteo())
    def test_the_device_draws_any_glance_weather_like_the_reference(self, answer):
        place, data = answer
        frame = glance(forecast_from(place, data, "fahrenheit"), None, 1800)
        if "weather" not in frame:
            return
        scene = replace(BASE, glance={"weather": frame["weather"]})
        self.renderer.set(scene)
        rendered = self.renderer.render(scene.frame, full=True)
        self.assertTrue((rendered.pixels == render(scene).pixels()).all())

    def test_without_weather_the_glance_is_todays_time_zone_frame(self):
        self.assertEqual(
            glance(None, "EST5EDT,M3.2.0,M11.1.0", 60),
            {"type": "glance", "tz": "EST5EDT,M3.2.0,M11.1.0", "ttl_s": 60},
        )

    def test_coming_rain_joins_the_condition_when_it_fits(self):
        dry = replace(
            recorded("Lafayette"),
            hours=[
                Hour("5PM", "cloudy", "Cloudy", 45),
                Hour("6PM", "rain", "Rain", 44),
            ],
        )
        self.assertEqual(glance_text(dry), "Clear, rain at 6PM")
        wet = replace(dry, sky="rain", text="Rain")
        self.assertEqual(glance_text(wet), "Rain")
        long = replace(dry, text="Thunderstorm, hail", sky="cloudy")
        self.assertEqual(glance_text(long), "Thunderstorm, hail")
        storm = replace(dry, hours=[Hour("7PM", "storm", "Thunderstorm", 50)])
        self.assertEqual(glance_text(storm), "Clear, storms at 7PM")


def recorded(name: str, temp: float = 57.2) -> Forecast:
    return Forecast(
        place=name,
        region="",
        country="",
        latitude=len(name),
        longitude=1.0,
        timezone="UTC",
        local_time=stamp(1, 10),
        unit="fahrenheit",
        temp=round(temp),
        sky="clear",
        text="Clear",
        high=60,
        low=50,
        hours=[Hour("11AM", "clear", "Clear", 58)],
    )


class CardChoiceTests(unittest.TestCase):
    def test_repeat_lookups_of_one_place_keep_a_weather_card(self):
        card = weather_card("t", [recorded("Lafayette", 40), recorded("Lafayette", 41)])
        self.assertEqual(card["kind"], "weather")
        self.assertEqual(card["data"]["temp"], 41)

    def test_two_places_list_both_with_their_numbers(self):
        card = weather_card("t", [recorded("Boston"), recorded("San Francisco")])
        self.assertEqual(card["kind"], "list")
        self.assertEqual(
            [item["title"] for item in card["data"]["items"]],
            ["Boston", "San Francisco"],
        )
        self.assertEqual(card["data"]["items"][0]["lead"], "57F")
        self.assertEqual(card["data"]["items"][0]["sub"], "Clear, H 60 L 50")

    def test_nothing_looked_up_means_no_card(self):
        self.assertIsNone(weather_card("t", []))


class LookupTests(unittest.TestCase):
    def run_lookup(self, handler, query="San Francisco, CA", unit="fahrenheit"):
        async def go():
            weather = Weather(httpx.AsyncClient(transport=httpx.MockTransport(handler)))
            try:
                return await weather.lookup(query, unit)
            finally:
                await weather.close()

        return asyncio.run(go())

    def test_lookup_asks_for_the_place_then_its_forecast(self):
        seen = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            if str(request.url).startswith(GEOCODE):
                return httpx.Response(200, json=fixture("geocode-san-francisco.json"))
            return httpx.Response(200, json=fixture("forecast-san-francisco.json"))

        forecast = self.run_lookup(handler, unit="celsius")
        self.assertEqual(forecast.place, "San Francisco")
        self.assertEqual(seen[0].url.params["name"], "San Francisco")
        self.assertTrue(str(seen[1].url).startswith(FORECAST))
        self.assertEqual(seen[1].url.params["temperature_unit"], "celsius")
        self.assertEqual(seen[1].url.params["timezone"], "auto")
        self.assertEqual(float(seen[1].url.params["latitude"]), 37.77493)

    def test_a_failing_service_is_a_weather_error(self):
        for response in (
            httpx.Response(500),
            httpx.Response(200, text="not json"),
            httpx.Response(200, json={"current": {}}),
        ):

            def handler(request: httpx.Request, response=response) -> httpx.Response:
                if str(request.url).startswith(GEOCODE):
                    return httpx.Response(
                        200, json=fixture("geocode-san-francisco.json")
                    )
                return response

            with self.assertRaises(WeatherError):
                self.run_lookup(handler)

    def test_no_such_place_is_a_weather_error(self):
        with self.assertRaises(WeatherError):
            self.run_lookup(lambda request: httpx.Response(200, json={}), "Qqqzz")


if __name__ == "__main__":
    unittest.main()
