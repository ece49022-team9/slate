import logging
import re
import zoneinfo
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Literal

import httpx
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)
from tzfpy import get_tz

from slate.time_zone import default_zone

logger = logging.getLogger("slate.home")
SEARCH = "https://geocoding-api.open-meteo.com/v1/search"
REVERSE = "https://nominatim.openstreetmap.org/reverse"
USER_AGENT = (
    "Slate/0.1 (home location lookup; +https://github.com/ece49022-team9/slate/issues)"
)
LOOKUP_SECONDS = 8
RESULTS = 5
CANDIDATES = 20
QUERY_LIMIT = 100
NAME_LIMIT = 80
COORDINATE_DIGITS = 2
PLAIN = r"^[^\x00-\x1f\x7f]*$"
TOWN_KEYS = ("city", "town", "village", "hamlet", "municipality", "suburb", "county")
US_STATES = {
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
COUNTRY_WORDS = {
    "usa": "us",
    "us": "us",
    "united states": "us",
    "america": "us",
    "uk": "gb",
    "united kingdom": "gb",
    "britain": "gb",
    "england": "gb",
}


class HideCoordinates(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple) and any(
            str(arg).startswith(REVERSE) for arg in record.args
        ):
            record.args = tuple(
                REVERSE if str(arg).startswith(REVERSE) else arg for arg in record.args
            )
        return True


logging.getLogger("httpx").addFilter(HideCoordinates())


class PlaceError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def clean(text: str) -> str:
    return " ".join(str(text or "").split())


def coarse(value: float) -> float:
    return round(value, COORDINATE_DIGITS) + 0.0


def zone_at(latitude: float, longitude: float) -> str:
    found = get_tz(longitude, latitude)
    try:
        zoneinfo.ZoneInfo(found)
    except (zoneinfo.ZoneInfoNotFoundError, ValueError):
        logger.error("slate.home: no usable time zone there (got %r); using UTC", found)
        return "UTC"
    return found


class Spot(BaseModel):
    model_config = ConfigDict(extra="ignore")
    city: str = Field(min_length=1, max_length=NAME_LIMIT, pattern=PLAIN)
    region: str = Field(default="", max_length=NAME_LIMIT, pattern=PLAIN)
    country: str = Field(min_length=1, max_length=NAME_LIMIT, pattern=PLAIN)
    latitude: float = Field(ge=-90, le=90, allow_inf_nan=False)
    longitude: float = Field(ge=-180, le=180, allow_inf_nan=False)

    def place(self) -> "Place":
        latitude, longitude = coarse(self.latitude), coarse(self.longitude)
        return Place(
            city=clean(self.city),
            region=clean(self.region),
            country=clean(self.country),
            latitude=latitude,
            longitude=longitude,
            time_zone=zone_at(latitude, longitude),
        )


class Place(Spot):
    model_config = ConfigDict(extra="forbid", frozen=True)
    time_zone: str = Field(min_length=1, max_length=64)

    @field_validator("latitude", "longitude")
    @classmethod
    def city_level(cls, value: float) -> float:
        return coarse(value)

    @model_validator(mode="after")
    def known_zone(self) -> "Place":
        try:
            zoneinfo.ZoneInfo(self.time_zone)
        except (zoneinfo.ZoneInfoNotFoundError, ValueError) as error:
            raise ValueError(f"Unknown time zone {self.time_zone!r}") from error
        return self

    @property
    def label(self) -> str:
        parts = [self.city]
        if self.region and self.region != self.city:
            parts.append(self.region)
        parts.append(self.country)
        return ", ".join(parts)


Homes = Callable[[str | None], Awaitable[Place | None]]
Audience = Literal["turn", "task", "live"]
CLOCK = "The time now:"


def stored(value: object) -> Place | None:
    if value is None:
        return None
    try:
        return Place.model_validate(value)
    except ValidationError as error:
        logger.error(
            "slate.home: ignored an unreadable saved home; bad fields: %s",
            sorted({str(entry["loc"][0]) for entry in error.errors() if entry["loc"]})
            or [type(value).__name__],
        )
        return None


def clock_line(zone: str, now: datetime) -> str:
    local = now.astimezone(zoneinfo.ZoneInfo(zone))
    hour = local.hour % 12 or 12
    return (
        f"{local:%A}, {local:%B} {local.day}, {local.year}, "
        f"{hour}:{local:%M} {'AM' if local.hour < 12 else 'PM'} {local.tzname()} "
        f"({zone}, {local.isoformat(timespec='seconds')})"
    )


def today_line(zone: str, now: datetime) -> str:
    local = now.astimezone(zoneinfo.ZoneInfo(zone))
    return f"{local:%A}, {local:%B} {local.day}, {local.year}"


def situation(place: Place | None, now: datetime, audience: Audience = "turn") -> str:
    if audience == "live":
        return live_situation(place, now)
    if place is None:
        clock = (
            "Current local date and time: "
            + clock_line(default_zone(), now)
            + ". That is Slate's default time zone, because this Slate has no home "
            "location yet."
        )
        if audience == "task":
            return clock + (
                " Nobody can tell you where the user is during this task. If it "
                "depends on where they are, such as the weather, local time or places "
                "nearby, and the task names no place, don't guess one: say in your "
                "summary that Slate doesn't know where it lives yet, and that the "
                "user can tell Slate their city."
            )
        return clock + (
            " If an answer depends on where the user is, such as the "
            "weather, local time or places nearby, ask which city they are in, then "
            "save it with the slate-device set_home_location tool so Slate knows "
            "next time."
        )
    they = "the task's words" if audience == "task" else "they"
    here = (
        "Current local date and time at this Slate: "
        + clock_line(place.time_zone, now)
        + f". This Slate's home is {place.label}. That is where the user is: use it "
        f"for the weather, the local time, places nearby, directions and reminders "
        f"whenever {they} name no place. A place {they} name always wins for that "
        f"request. Give times in this time zone unless {they} ask about another place."
    )
    if audience == "task":
        return here
    return here + (
        " Don't ask where they are. If they say they moved, or that "
        "Slate now lives somewhere else, call the slate-device set_home_location "
        "tool with the scope and the new city, then confirm the city it saved."
    )


def live_zone(place: Place | None) -> str:
    return place.time_zone if place else default_zone()


def live_clock(zone: str, now: datetime) -> str:
    local = now.astimezone(zoneinfo.ZoneInfo(zone))
    hour = local.hour % 12 or 12
    return (
        f"{hour}:{local:%M} {'AM' if local.hour < 12 else 'PM'} {local.tzname()} "
        f"on {local:%A}, {local:%B} {local.day}, {local.year}"
    )


def live_situation(place: Place | None, now: datetime) -> str:
    zone = live_zone(place)
    if place is None:
        where = (
            "This Slate has no home location yet, so use Slate's default time "
            f"zone, {zone}."
        )
    else:
        where = (
            f"This Slate's home is {place.label}, in the {zone} time zone. That "
            "is where the user is unless they name another place."
        )
    return where + (
        f" It was {live_clock(zone, now)} when this was written. A note that "
        f'starts "{CLOCK}" gives the time later in the call. When they ask the '
        "time, the date, or the day of the week here, answer it yourself from the "
        "latest of these, without delegating. For the time somewhere else, the "
        "weather, or anything else about where they are, delegate it to the Slate "
        "agent. When they say they moved, or where they live or where Slate is, "
        "delegate that too, so the Slate agent can save it."
    )


def wanted(query: str) -> tuple[str, list[str]]:
    query = clean(query)
    if not 1 <= len(query) <= QUERY_LIMIT or not re.fullmatch(PLAIN, query):
        raise PlaceError(400, "Type a city, like West Lafayette, Indiana")
    name, *within = [part.strip() for part in query.split(",")]
    if not name:
        raise PlaceError(400, "Type a city, like West Lafayette, Indiana")
    return name, [token for part in within if (token := plain_words(part))]


def plain_words(text: str) -> str:
    words = clean(str(text or "").replace(".", " ")).lower().split()
    if words and all(len(word) == 1 for word in words):
        return "".join(words)
    return " ".join(words)


def fits(result: dict, within: list[str]) -> bool:
    fields = {
        plain_words(result.get(key))
        for key in ("admin1", "admin2", "admin3", "country")
    }
    code = str(result.get("country_code") or "").lower()
    for part in within:
        region = US_STATES.get(part) if code == "us" else None
        if part in fields or region in fields:
            continue
        if part == code or COUNTRY_WORDS.get(part) == code:
            continue
        if any(field.startswith(part) for field in fields if field):
            continue
        return False
    return True


def centroid(found: dict, key: str, fallback: float) -> float:
    try:
        value = float(found[key])
    except (KeyError, TypeError, ValueError):
        return fallback
    limit = 90 if key == "lat" else 180
    if value != value or not -limit <= value <= limit:
        return fallback
    if abs(value - fallback) > 1:
        return fallback
    return value


class Places:
    def __init__(self, client: httpx.AsyncClient | None = None) -> None:
        self.client = client or httpx.AsyncClient(timeout=LOOKUP_SECONDS)

    async def fetch(self, url: str, params: dict) -> dict:
        try:
            response = await self.client.get(
                url, params=params, headers={"User-Agent": USER_AGENT}
            )
            response.raise_for_status()
            return response.json()
        except (httpx.HTTPError, ValueError) as error:
            logger.warning("slate.home: lookup at %s failed: %r", url, error)
            raise PlaceError(
                502, "Couldn't look up places right now; try again"
            ) from error

    async def search(self, query: str) -> list[Place]:
        name, within = wanted(query)
        found = await self.fetch(
            SEARCH,
            {"name": name, "count": CANDIDATES, "language": "en", "format": "json"},
        )
        places: list[Place] = []
        labels: set[str] = set()
        for result in found.get("results") or []:
            if not fits(result, within):
                continue
            try:
                place = Spot(
                    city=result.get("name") or "",
                    region=result.get("admin1") or "",
                    country=result.get("country") or result.get("country_code") or "",
                    latitude=result["latitude"],
                    longitude=result["longitude"],
                ).place()
            except (KeyError, TypeError, ValidationError):
                logger.warning("slate.home: skipped an unreadable search result")
                continue
            if place.label in labels:
                continue
            labels.add(place.label)
            places.append(place)
            if len(places) == RESULTS:
                break
        return places

    async def best(self, query: str) -> Place:
        places = await self.search(query)
        if not places:
            raise PlaceError(404, f"Couldn't find a place called {clean(query)}")
        return places[0]

    async def near(self, latitude: float, longitude: float) -> Place:
        try:
            Spot(city="here", country="here", latitude=latitude, longitude=longitude)
        except ValidationError as error:
            raise PlaceError(400, "Those coordinates are not on Earth") from error
        latitude, longitude = coarse(latitude), coarse(longitude)
        found = await self.fetch(
            REVERSE,
            {
                "lat": f"{latitude:.{COORDINATE_DIGITS}f}",
                "lon": f"{longitude:.{COORDINATE_DIGITS}f}",
                "format": "jsonv2",
                "zoom": 10,
                "accept-language": "en",
            },
        )
        address = found.get("address") if isinstance(found, dict) else None
        if not isinstance(address, dict):
            address = {}
        city = next(
            (
                address[key]
                for key in TOWN_KEYS
                if isinstance(address.get(key), str) and clean(address[key])
            ),
            "",
        )
        country = address.get("country")
        if not city or not isinstance(country, str) or not clean(country):
            raise PlaceError(404, "Couldn't name a city there; type one instead")
        region = address.get("state")
        try:
            return Spot(
                city=clean(city)[:NAME_LIMIT],
                region=clean(region)[:NAME_LIMIT] if isinstance(region, str) else "",
                country=clean(country)[:NAME_LIMIT],
                latitude=centroid(found, "lat", latitude),
                longitude=centroid(found, "lon", longitude),
            ).place()
        except ValidationError as error:
            logger.warning(
                "slate.home: the nearest town record was unusable: %s",
                sorted({str(entry["loc"][0]) for entry in error.errors()}),
            )
            raise PlaceError(
                404, "Couldn't name a city there; type one instead"
            ) from error

    async def close(self) -> None:
        await self.client.aclose()
