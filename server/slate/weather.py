import logging
import math
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

import httpx

from slate.home import Place
from slate.screen.cards import verdict

logger = logging.getLogger("slate.weather")
GEOCODE = "https://geocoding-api.open-meteo.com/v1/search"
FORECAST = "https://api.open-meteo.com/v1/forecast"
SOURCE = "Open-Meteo"
CANDIDATES = 10
HOURS = 4
CARD_TTL_SECONDS = 90
LIST_PLACES = 3
PLACE_LIMIT = 24
TEXT_LIMIT = 24
LIST_TITLE_LIMIT = 28
LIST_SUB_LIMIT = 28
TEMP = (-99, 199)
CITY_DECIMALS = 2
FAHRENHEIT_COUNTRIES = ("united states", "us", "liberia", "myanmar", "belize", "palau")
WET = {"rain": "rain", "snow": "snow", "storm": "storms"}
Unit = Literal["fahrenheit", "celsius"]
CONDITIONS = {
    0: ("clear", "Clear"),
    1: ("clear", "Mostly clear"),
    2: ("partly_cloudy", "Partly cloudy"),
    3: ("cloudy", "Cloudy"),
    45: ("fog", "Fog"),
    48: ("fog", "Freezing fog"),
    51: ("rain", "Light drizzle"),
    53: ("rain", "Drizzle"),
    55: ("rain", "Heavy drizzle"),
    56: ("rain", "Freezing drizzle"),
    57: ("rain", "Freezing drizzle"),
    61: ("rain", "Light rain"),
    63: ("rain", "Rain"),
    65: ("rain", "Heavy rain"),
    66: ("rain", "Freezing rain"),
    67: ("rain", "Freezing rain"),
    71: ("snow", "Light snow"),
    73: ("snow", "Snow"),
    75: ("snow", "Heavy snow"),
    77: ("snow", "Snow grains"),
    80: ("rain", "Light showers"),
    81: ("rain", "Showers"),
    82: ("rain", "Heavy showers"),
    85: ("snow", "Snow showers"),
    86: ("snow", "Heavy snow showers"),
    95: ("storm", "Thunderstorm"),
    96: ("storm", "Thunderstorm, hail"),
    99: ("storm", "Thunderstorm, hail"),
}
NIGHT_SKIES = ("clear", "partly_cloudy")
STATES = {
    "al": "alabama",
    "ak": "alaska",
    "az": "arizona",
    "ar": "arkansas",
    "ca": "california",
    "co": "colorado",
    "ct": "connecticut",
    "de": "delaware",
    "dc": "district of columbia",
    "fl": "florida",
    "ga": "georgia",
    "hi": "hawaii",
    "id": "idaho",
    "il": "illinois",
    "in": "indiana",
    "ia": "iowa",
    "ks": "kansas",
    "ky": "kentucky",
    "la": "louisiana",
    "me": "maine",
    "md": "maryland",
    "ma": "massachusetts",
    "mi": "michigan",
    "mn": "minnesota",
    "ms": "mississippi",
    "mo": "missouri",
    "mt": "montana",
    "ne": "nebraska",
    "nv": "nevada",
    "nh": "new hampshire",
    "nj": "new jersey",
    "nm": "new mexico",
    "ny": "new york",
    "nc": "north carolina",
    "nd": "north dakota",
    "oh": "ohio",
    "ok": "oklahoma",
    "or": "oregon",
    "pa": "pennsylvania",
    "ri": "rhode island",
    "sc": "south carolina",
    "sd": "south dakota",
    "tn": "tennessee",
    "tx": "texas",
    "ut": "utah",
    "vt": "vermont",
    "va": "virginia",
    "wa": "washington",
    "wv": "west virginia",
    "wi": "wisconsin",
    "wy": "wyoming",
}
COUNTRY_ALIASES = {
    "usa": "us",
    "u.s.": "us",
    "u.s.a.": "us",
    "united states of america": "us",
    "america": "us",
    "uk": "gb",
    "u.k.": "gb",
    "england": "gb",
    "scotland": "gb",
    "wales": "gb",
    "britain": "gb",
    "great britain": "gb",
}


class WeatherError(Exception):
    pass


@dataclass(frozen=True)
class Hour:
    at: str
    sky: str
    text: str
    temp: int


@dataclass(frozen=True)
class Forecast:
    place: str
    region: str
    country: str
    latitude: float
    longitude: float
    timezone: str
    local_time: str
    unit: Unit
    temp: int
    sky: str
    text: str
    high: int
    low: int
    hours: list[Hour] = field(default_factory=list)
    source: str = SOURCE

    @property
    def key(self) -> tuple[float, float]:
        return (round(self.latitude, 2), round(self.longitude, 2))

    @property
    def full_place(self) -> str:
        return ", ".join(
            part for part in (self.place, self.region, self.country) if part
        )


def whole(value: float) -> int:
    return math.floor(value + 0.5)


def ascii_text(text: str) -> str:
    folded = unicodedata.normalize("NFKD", text)
    kept = "".join(ch for ch in folded if 32 <= ord(ch) <= 126)
    return " ".join(kept.split())


def clipped(text: str, limit: int) -> str:
    text = ascii_text(text)
    if len(text) <= limit:
        return text
    cut = text[:limit].rstrip()
    if " " in cut and text[limit] != " ":
        cut = cut.rsplit(" ", 1)[0].rstrip(" ,")
    return cut


def condition(code: object, is_day: object = 1) -> tuple[str, str]:
    if isinstance(code, bool) or not isinstance(code, int | float):
        raise WeatherError(f"The forecast has no weather code ({code!r})")
    sky, text = CONDITIONS.get(int(code), ("cloudy", "Cloudy"))
    if is_day == 0 and sky in NIGHT_SKIES:
        sky = "night"
    return sky, text


def hour_label(stamp: str) -> str:
    hour = datetime.fromisoformat(stamp).hour
    return f"{hour % 12 or 12}{'AM' if hour < 12 else 'PM'}"


def split_place(query: str) -> tuple[str, list[str]]:
    parts = [part.strip() for part in query.split(",") if part.strip()]
    if not parts:
        raise WeatherError("Say which place to look up")
    return parts[0], [part.lower() for part in parts[1:]]


def qualifier_fits(qualifier: str, result: dict) -> bool:
    region = str(result.get("admin1") or "").lower()
    country = str(result.get("country") or "").lower()
    code = str(result.get("country_code") or "").lower()
    wanted = COUNTRY_ALIASES.get(qualifier, qualifier)
    if code == "us" and STATES.get(qualifier) == region:
        return True
    return qualifier in (region, country) or wanted == code


def choose_place(query: str, results: list[dict]) -> dict:
    _, qualifiers = split_place(query)
    usable = [
        each
        for each in results
        if isinstance(each, dict)
        and isinstance(each.get("latitude"), int | float)
        and isinstance(each.get("longitude"), int | float)
    ]
    fitting = [
        each
        for each in usable
        if all(qualifier_fits(qualifier, each) for qualifier in qualifiers)
    ]
    if not fitting:
        raise WeatherError(f"Couldn't find a place called {query}")
    return fitting[0]


def forecast_from(place: dict, data: dict, unit: Unit) -> Forecast:
    try:
        current = data["current"]
        hourly = data["hourly"]
        daily = data["daily"]
        now = str(current["time"])
        sky, text = condition(current["weather_code"], current.get("is_day", 1))
        temp = whole(current["temperature_2m"])
        high = whole(daily["temperature_2m_max"][0])
        low = whole(daily["temperature_2m_min"][0])
        hours = []
        for index, stamp in enumerate(hourly["time"]):
            if stamp <= now:
                continue
            value = hourly["temperature_2m"][index]
            code = hourly["weather_code"][index]
            if value is None or code is None:
                continue
            day = hourly.get("is_day", [1] * len(hourly["time"]))[index]
            hour_sky, hour_text = condition(code, day)
            hours.append(Hour(hour_label(stamp), hour_sky, hour_text, whole(value)))
            if len(hours) == HOURS:
                break
    except (KeyError, IndexError, TypeError, ValueError) as error:
        raise WeatherError(f"The forecast came back incomplete: {error!r}") from error
    low, high = min(low, high, temp), max(low, high, temp)
    return Forecast(
        place=ascii_text(str(place.get("name") or "")),
        region=ascii_text(str(place.get("admin1") or "")),
        country=ascii_text(str(place.get("country") or "")),
        latitude=float(place["latitude"]),
        longitude=float(place["longitude"]),
        timezone=str(data.get("timezone") or place.get("timezone") or ""),
        local_time=now,
        unit=unit,
        temp=temp,
        sky=sky,
        text=text,
        high=high,
        low=low,
        hours=hours,
    )


class Weather:
    def __init__(self, client: httpx.AsyncClient | None = None) -> None:
        self.client = client or httpx.AsyncClient(timeout=10)

    async def get(self, url: str, params: dict) -> dict:
        try:
            response = await self.client.get(url, params=params)
            response.raise_for_status()
            return response.json()
        except (httpx.HTTPError, ValueError) as error:
            logger.warning("slate.weather: %s failed for %s: %r", url, params, error)
            raise WeatherError("The weather service didn't answer") from error

    async def lookup(self, query: str, unit: Unit = "fahrenheit") -> Forecast:
        name, _ = split_place(query)
        found = await self.get(
            GEOCODE,
            {"name": name, "count": CANDIDATES, "language": "en", "format": "json"},
        )
        place = choose_place(query, found.get("results") or [])
        return await self.forecast(place, unit, query)

    async def at_home(self, home: Place, unit: Unit | None = None) -> Forecast:
        place = {
            "name": home.city,
            "admin1": home.region,
            "country": home.country,
            "latitude": round(home.latitude, CITY_DECIMALS),
            "longitude": round(home.longitude, CITY_DECIMALS),
            "timezone": home.time_zone,
        }
        return await self.forecast(place, unit or home_unit(home), "home")

    async def forecast(self, place: dict, unit: Unit, asked: str) -> Forecast:
        data = await self.get(
            FORECAST,
            {
                "latitude": place["latitude"],
                "longitude": place["longitude"],
                "current": "temperature_2m,weather_code,is_day",
                "hourly": "temperature_2m,weather_code,is_day",
                "daily": "temperature_2m_max,temperature_2m_min",
                "temperature_unit": unit,
                "timezone": "auto",
                "forecast_days": 2,
            },
        )
        forecast = forecast_from(place, data, unit)
        logger.info(
            "slate.weather: %r is %s, %s %s, %s",
            asked,
            forecast.full_place,
            forecast.temp,
            unit,
            forecast.text,
        )
        return forecast

    async def close(self) -> None:
        await self.client.aclose()


def for_agent(forecast: Forecast) -> dict:
    return {
        "place": forecast.full_place,
        "local_time": forecast.local_time,
        "unit": forecast.unit,
        "temperature": forecast.temp,
        "condition": forecast.text,
        "high_today": forecast.high,
        "low_today": forecast.low,
        "next_hours": [
            {"time": hour.at, "temperature": hour.temp, "condition": hour.text}
            for hour in forecast.hours
        ],
        "source": forecast.source,
        "note": "Slate shows this forecast on its screen. Answer from these numbers.",
    }


def fits(value: int) -> bool:
    return TEMP[0] <= value <= TEMP[1]


def distinct(forecasts: list[Forecast]) -> list[Forecast]:
    latest: dict[tuple[float, float], Forecast] = {}
    for forecast in forecasts:
        latest.pop(forecast.key, None)
        latest[forecast.key] = forecast
    return list(latest.values())


def weather_data(forecast: Forecast) -> dict:
    data = {
        "place": clipped(forecast.place, PLACE_LIMIT) or "Weather",
        "temp": forecast.temp,
        "sky": forecast.sky,
        "text": clipped(forecast.text, TEXT_LIMIT),
        "high": forecast.high,
        "low": forecast.low,
        "source": forecast.source,
    }
    hours = [
        {"at": hour.at, "sky": hour.sky, "temp": hour.temp}
        for hour in forecast.hours
        if fits(hour.temp)
    ]
    if hours:
        data["hours"] = hours[:HOURS]
    return data


def list_data(forecasts: list[Forecast]) -> dict:
    letter = "F" if forecasts[0].unit == "fahrenheit" else "C"
    items = []
    for forecast in forecasts[:LIST_PLACES]:
        range_text = f", H {forecast.high} L {forecast.low}"
        text = clipped(forecast.text, LIST_SUB_LIMIT - len(range_text))
        items.append(
            {
                "lead": f"{forecast.temp}{letter}",
                "title": clipped(forecast.place, LIST_TITLE_LIMIT) or "Weather",
                "sub": text + range_text,
                "tone": "info",
            }
        )
    return {"label": f"Weather, {len(forecasts)} places", "items": items}


def weather_card(turn_id: str, forecasts: list[Forecast]) -> dict | None:
    places = [
        each
        for each in distinct(forecasts)
        if all(fits(value) for value in (each.temp, each.high, each.low))
    ]
    if not places:
        return None
    units = {each.unit for each in places}
    if len(places) == 1 or len(units) > 1:
        kind, data = "weather", weather_data(places[-1])
    else:
        kind, data = "list", list_data(places)
    card = {
        "type": "card",
        "turn_id": turn_id,
        "card_id": f"weather-{len(places)}",
        "kind": kind,
        "ttl_s": CARD_TTL_SECONDS,
        "data": data,
    }
    if verdict(card) != "show":
        logger.error("slate.weather: built a card the device would reject: %s", card)
        return None
    return card


def home_unit(home: Place) -> Unit:
    country = home.country.strip().lower()
    return "fahrenheit" if country in FAHRENHEIT_COUNTRIES else "celsius"


def glance_text(forecast: Forecast) -> str:
    text = clipped(forecast.text, TEXT_LIMIT)
    if forecast.sky in WET:
        return text
    coming = next((hour for hour in forecast.hours if hour.sky in WET), None)
    if coming is None:
        return text
    longer = f"{text}, {WET[coming.sky]} at {coming.at}"
    return longer if len(longer) <= TEXT_LIMIT else text


def glance(forecast: Forecast | None, zone: str | None, ttl_s: int) -> dict | None:
    frame: dict = {"type": "glance"}
    if zone:
        frame["tz"] = zone
    frame["ttl_s"] = ttl_s
    if forecast is not None and fits(forecast.temp):
        frame["weather"] = {
            "temp": forecast.temp,
            "sky": forecast.sky,
            "text": glance_text(forecast),
        }
    if verdict(frame) != "show":
        logger.error("slate.weather: built a glance the device would reject: %s", frame)
        return None
    return frame
